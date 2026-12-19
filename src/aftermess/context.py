"""Collect Python definitions and usage evidence from committed blobs, without imports."""

import ast
import tokenize
from collections import defaultdict
from dataclasses import replace
from io import BytesIO
from pathlib import Path, PurePosixPath

from . import boundaries, entrypoints, replay, resources
from ._git import git, project_sources, repository, resolve_commit
from .schema import CallSite, Context, Definition, Module, Target


def _files(repo: Path, revision: str) -> dict[str, str]:
    files = {}
    for row in git(repo, "ls-tree", "-rz", revision).split(b"\0"):
        if row.startswith(b"100") and (row.endswith(b".py") or row.lower().endswith(b"pyvenv.cfg")):
            info, path = row.split(b"\t", 1)
            files[path.decode("utf-8", "surrogateescape")] = info.split()[2].decode()
    return files


def _diff(repo: Path, old: str, new: str, paths: set[str]) -> str:
    """Limit the patch to indexed paths, including changes with literal wildcard names."""
    options = "--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "--no-textconv"
    chunks = []
    batch = []
    size = 0
    for path in sorted(paths):
        # Keep path arguments below the Windows command line limit.
        if batch and size + len(path) > 12000:
            chunks.append(git(repo, *options, old, new, "--", *batch))
            batch, size = [], 0
        batch.append(path)
        size += len(path) + 3
    if batch:
        chunks.append(git(repo, *options, old, new, "--", *batch))
    return b"".join(chunks).decode("utf-8", "replace")


def _sources(repo: Path, objects: set[str]) -> dict[str, bytes]:
    """Read each distinct blob once, even when it occurs in both versions."""
    if not objects:
        return {}
    request = "".join(f"{sha}\n" for sha in sorted(objects)).encode()
    response = BytesIO(git(repo, "cat-file", "--batch", data=request))
    sources = {}
    while header := response.readline():
        sha, kind, size = header.split()
        if kind != b"blob":
            raise ValueError("Expected a file in the revision")
        sources[sha.decode()] = response.read(int(size))
        if response.read(1) != b"\n":
            raise ValueError("Incomplete file data")
    return sources


def _is_test(file: str) -> bool:
    path = PurePosixPath(file)
    return (
        bool({"tests", "test"} & set(path.parts[:-1]))
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
        or path.name in {"test.py", "conftest.py"}
    )


def _packages(files: dict[str, str], trees: dict[str, ast.Module]) -> set[str]:
    """A relative import also identifies a package without an initializer."""
    # Even an initializer that cannot parse defines a package. Importing it
    # during preflight must expose the error.
    packages = {f.rsplit("/", 1)[0] for f in files if f.endswith("/__init__.py")}
    for file, tree in trees.items():
        path = PurePosixPath(file)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                for parent in path.parents[: node.level]:
                    if parent.parts:
                        packages.add(parent.as_posix())
    return packages


def _definition(
    file: str, lines: list[str], node: ast.FunctionDef | ast.AsyncFunctionDef
) -> Definition:
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    signature = f"{node.name}({ast.unparse(node.args)})"
    if isinstance(node, ast.AsyncFunctionDef):
        signature = "async " + signature
    if node.returns:
        signature += " -> " + ast.unparse(node.returns)
    return Definition(file, node.lineno, signature, "".join(lines[start - 1 : node.end_lineno]))


class _Index(ast.NodeVisitor):
    """Index lexical calls, including aliases, constructors and simple receiver bindings."""

    def __init__(self, file: str, raw: bytes):
        encoding, _ = tokenize.detect_encoding(BytesIO(raw).readline)
        source = raw.decode(encoding)
        self.lines = source.splitlines(keepends=True)
        self.is_test = _is_test(file)
        self.file = file
        self.tree = ast.parse(source, filename=file)

    def index(self, module: str):
        self.module = module
        self.package = module if self.file.endswith("/__init__.py") else module.rpartition(".")[0]
        self.scope = self.module
        self.names: dict[str, str] = {}
        self.imports: dict[str, str] = {}
        self.definitions: dict[str, Definition] = {}
        self.calls: list[tuple[str, int, str]] = []
        self.visit(self.tree)

    def _resolve(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.names.get(node.id, f"{self.module}.{node.id}")
        if isinstance(node, ast.Attribute):
            base = node.value.func if isinstance(node.value, ast.Call) else node.value
            owner = self._resolve(base)
            return f"{owner}.{node.attr}" if owner else ""
        return ""

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            first = alias.name.split(".")[0]
            self.names[alias.asname or first] = alias.name if alias.asname else first

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        prefix = node.module or ""
        if node.level:
            parts = self.package.split(".")
            base = parts[: max(0, len(parts) + 1 - node.level)]
            prefix = ".".join([*base, prefix]).strip(".")
        for alias in node.names:
            local = alias.asname or alias.name
            self.names[local] = f"{prefix}.{alias.name}".lstrip(".")
            if self.scope == self.module:
                self.imports[f"{self.module}.{local}"] = self.names[local]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        outer, names = self.scope, self.names
        self.scope = f"{outer}.{node.name}"
        self.names = names.copy()
        self.names.update({"self": self.scope, "cls": self.scope})
        self.generic_visit(node)
        self.scope, self.names = outer, names

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, names = self.scope, self.names
        self.scope = f"{outer}.{node.name}"
        if outer == self.module:
            names[node.name] = self.scope
            self.imports.pop(self.scope, None)
        if not self.is_test:
            self.definitions[self.scope] = _definition(self.file, self.lines, node)
        self.names = names.copy()
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.arg not in {"self", "cls"}:
                self.names[arg.arg] = self._resolve(arg.annotation) if arg.annotation else ""
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.names[item.name] = f"{self.scope}.{item.name}"
        self.generic_visit(node)
        self.scope, self.names = outer, names

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        value = node.value.func if isinstance(node.value, ast.Call) else node.value
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.names[target.id] = self._resolve(value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            self.names[node.target.id] = self._resolve(node.annotation)

    def visit_Call(self, node: ast.Call) -> None:
        if key := self._resolve(node.func):
            self.calls.append((key, node.lineno, ast.unparse(node)))
        self.generic_visit(node)


class _Revision:
    def __init__(self, revision: str, indexes: list[_Index]):
        self.definitions = {}
        self.aliases = {}
        self.sites = defaultdict(list)
        self.modules = {index.file: (index.module, index.package) for index in indexes}
        for index in indexes:
            self.definitions.update(index.definitions)
            self.aliases.update(index.imports)
        # A project may also use absolute imports from the source directory.
        for module, _ in self.modules.values():
            if module.startswith("src."):
                self.aliases.setdefault(module[4:], module)
        for index in indexes:
            for name, line, expression in index.calls:
                key = self.resolve(name)
                if key + ".__init__" in self.definitions:
                    key += ".__init__"
                if key in self.definitions:
                    self.sites[key].append(CallSite(revision, index.file, line, expression))

    def resolve(self, name: str) -> str:
        """Follow explicit re-exports without running package initializers."""
        seen = set()
        while name not in self.definitions:
            prefix = name
            while prefix and prefix not in self.aliases:
                prefix = prefix.rpartition(".")[0]
            if not prefix or prefix in seen:
                break
            seen.add(prefix)
            name = self.aliases[prefix] + name[len(prefix) :]
        return name


def _match(left: _Revision, right: _Revision, deleted: set[str], added: set[str]):
    """Pair by import path, then by unambiguous same-package moves between files."""
    old, new = left.definitions, right.definitions
    lost = defaultdict(list)
    found = defaultdict(list)
    for keys, revision, paths, groups in (
        (old.keys() - new.keys(), left, deleted, lost),
        (new.keys() - old.keys(), right, added, found),
    ):
        for key in keys:
            definition = revision.definitions[key]
            if definition.file in paths:
                module, package = revision.modules[definition.file]
                groups[package, key.removeprefix(module + "."), definition.signature].append(key)
    moves = {
        lost[k][0]: found[k][0]
        for k in lost.keys() & found.keys()
        if len(lost[k]) == len(found[k]) == 1
    }
    for key in sorted((old.keys() | new.keys()) - set(moves.values())):
        yield left.resolve(key), right.resolve(moves.get(key, key))


def _pair(changes: tuple[Target, ...]) -> tuple[list[Target], dict[str, str]]:
    """Merge unambiguous visibility changes, including extractions into new modules."""
    removed = defaultdict(list)
    added = defaultdict(list)
    for target in changes:
        if target.old and target.new:
            continue
        owner, _, leaf = target.function.rpartition(".")
        if leaf.startswith("__"):
            continue
        definition = target.old or target.new
        signature = definition.signature
        key = (owner, leaf.lstrip("_"), signature.startswith("async "), signature.partition("(")[2])
        (removed if target.old else added)[key].append(target)
    aliases = {}
    pairs = {}
    for key, left in removed.items():
        right = added[key]
        if len(left) != 1 or len(right) != 1:
            continue
        a, b = left[0], right[0]
        # A shared caller is particularly useful for a cross-package move.
        old_files = {c.file for c in a.call_sites + a.tests} | {a.old.file}
        new_files = {c.file for c in b.call_sites + b.tests} | {b.new.file}
        if not old_files & new_files and a.function == b.function:
            continue
        aliases[a.id] = b.id
        pairs[b.id] = replace(
            b, old=a.old, call_sites=a.call_sites + b.call_sites, tests=a.tests + b.tests
        )
    return [pairs.get(t.id, t) for t in changes if t.id not in aliases], aliases


def _constants(tree: ast.Module, definition: Definition) -> tuple[str, ...]:
    """Include referenced numeric thresholds and pattern definitions, not module contents."""
    values = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            name, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            name, value = stmt.target, stmt.value
        else:
            continue
        if not isinstance(name, ast.Name) or name.id not in definition.source:
            continue
        if (
            isinstance(value, ast.Constant)
            and type(value.value) in (int, float)
            or isinstance(value, ast.Call)
            and ast.unparse(value.func) == "re.compile"
        ):
            values.append(ast.unparse(stmt))
    return tuple(values)


def collect(repo: Path, old: str, new: str) -> Context:
    """Read two arbitrary commits, including usage in unchanged Python files.

    The evidence is static. Dynamic dispatch can be unresolved. Files that fail
    to parse on either side are reported and omitted on both sides.
    """
    repo = repository(repo)
    old, new = resolve_commit(repo, old), resolve_commit(repo, new)
    before, after = _files(repo, old), _files(repo, new)
    # An environment marker added on just one side must not create phantom deletions.
    selected = project_sources(before.keys() | after.keys())
    before = {f: sha for f, sha in before.items() if f in selected}
    after = {f: sha for f, sha in after.items() if f in selected}
    patch = _diff(repo, old, new, {p for p in selected if before.get(p) != after.get(p)})
    sources = _sources(repo, set(before.values()) | set(after.values()))
    indexes = {}
    skipped = set()
    for file, sha in sorted(before.items() | after.items()):
        try:
            indexes[file, sha] = _Index(file, sources[sha])
        except (SyntaxError, ValueError, RecursionError):
            skipped.add(file)

    def snapshot(ref, files):
        return _Revision(ref, [indexes[f, sha] for f, sha in files.items() if f not in skipped])

    trees = {
        ref: {f: indexes[f, sha].tree for f, sha in files.items() if f not in skipped}
        for ref, files in ((old, before), (new, after))
    }
    dirs = {old: _packages(before, trees[old]), new: _packages(after, trees[new])}
    # Match the same definition across a change in package layout. Imports at run
    # time still use each revision's own package names.
    common = dirs[old] | dirs[new]
    for index in indexes.values():
        index.index(Module.from_file(index.file, common).name)
    left, right = snapshot(old, before), snapshot(new, after)
    targets = []
    for a, b in _match(left, right, before.keys() - after.keys(), after.keys() - before.keys()):
        previous, current = left.definitions.get(a), right.definitions.get(b)
        if (
            previous
            and current
            and previous.file == current.file
            and previous.source == current.source
        ):
            continue
        definition = previous or current
        module, _ = (left if previous else right).modules[definition.file]
        name = (a if previous else b).removeprefix(module + ".")
        sites = left.sites[a] + right.sites[b]
        targets.append(
            Target(
                id=f"t{len(targets) + 1}",
                function=name,
                old=previous,
                new=current,
                call_sites=tuple(site for site in sites if not _is_test(site.file)),
                tests=tuple(site for site in sites if _is_test(site.file)),
            )
        )
    changes = tuple(targets)
    targets, aliases = _pair(changes)
    previous, current = trees[old], trees[new]
    targets = [
        replace(t, constants=_constants(current[t.new.file], t.new)) if t.new else t
        for t in targets
    ]
    records, bounds = boundaries.scan(
        patch, targets, previous, {f: tree for f, tree in current.items() if not _is_test(f)}
    )
    unchanged = {f for f in previous.keys() & current.keys() if before[f] == after[f]}
    replays = replay.collect(targets, old, previous, current, unchanged)

    def members(revision, sources):
        result = {}
        for name, d in revision.definitions.items():
            module, _ = revision.modules[d.file]
            local = name.removeprefix(module + ".")
            if "." in local:
                result[d.file, local] = d
        for file, tree in sources.items():
            for cls in tree.body:
                if (
                    isinstance(cls, ast.ClassDef)
                    and not cls.bases
                    and any(
                        ast.unparse(d).partition("(")[0].split(".")[-1] == "dataclass"
                        for d in cls.decorator_list
                    )
                ):
                    key = (file, cls.name + ".__init__")
                    if key not in result:
                        result[key] = Definition(
                            file, cls.lineno, cls.name + "()", ast.unparse(cls)
                        )
        return result

    first, second = members(left, previous), members(right, current)
    return Context(
        old,
        new,
        patch,
        tuple(targets + records),
        tuple(sorted(skipped)),
        changes,
        aliases,
        tuple(bounds),
        tuple(replays),
        tuple(entrypoints.collect(left, right, previous, current, targets + records)),
        *resources.catalog(
            {k: v for k, v in previous.items() if not _is_test(k)},
            {k: v for k, v in current.items() if not _is_test(k)},
        ),
        actions=resources.actions({k: v for k, v in current.items() if not _is_test(k)}),
        members={key: (first.get(key), second.get(key)) for key in first.keys() | second.keys()},
        modules={
            ref: {file: Module.from_file(file, dirs[ref]) for file in files}
            for ref, files in ((old, before), (new, after))
        },
    )
