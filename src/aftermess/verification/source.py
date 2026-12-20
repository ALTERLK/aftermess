"""Build review material from the two committed trees, including module-level edits."""

import ast
import configparser
import re
import tokenize
import tomllib
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import context
from .._git import git
from ..schema import Context
from .interfaces import Declaration, declarations

_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def configuration(tree: Path) -> str:
    """Resolve only local configuration, even for checkouts inside another project."""
    for name in (
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "tox.ini",
        "setup.cfg",
    ):
        path = tree / name
        if not path.is_file() or path.is_symlink():
            continue
        if name == "pyproject.toml":
            with path.open("rb") as stream:
                if "pytest" not in tomllib.load(stream).get("tool", {}):
                    continue
        if name in ("setup.cfg", "tox.ini"):
            parser = configparser.RawConfigParser(strict=False)
            try:
                parser.read(path, encoding="utf-8-sig")
            except configparser.Error as exc:
                raise ValueError(f"Invalid configuration: {name}") from exc
            if not parser.has_section("pytest" if name == "tox.ini" else "tool:pytest"):
                continue
        return name
    return ""


def read(tree: Path, path: str) -> str:
    source = tree / path
    if not source.resolve().is_relative_to(tree) or source.is_symlink():
        raise ValueError(f"Source outside checkout: {path}")
    with tokenize.open(source) as stream:
        return stream.read()


@dataclass(frozen=True)
class Revision:
    sha: str
    modules: dict[str, str]
    blocks: dict[str, list[tuple[int, int]]]
    related: tuple[str, ...]
    symbols: dict[str, dict[str, int]]
    protected: frozenset[str]
    interfaces: dict[str, dict[tuple[str, str, str], Declaration]] = field(default_factory=dict)

    @property
    def targets(self):
        return {path: self.modules[path] for path in self.blocks}


def _symbols(tree, modules, edits):
    """Index definitions in changed files, including the owners of changed methods."""
    protected = set()
    symbols = {}
    contracts = {}

    def visit(nodes, prefix, file):
        for node in nodes:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            name = f"{prefix}.{node.name}"
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            symbols[file][name] = start
            if any(start <= end and node.end_lineno >= begin for begin, end in edits[file]):
                protected.add(name)
            if isinstance(node, ast.ClassDef):
                visit(node.body, name, file)

    for file in edits:
        symbols[file] = {}
        protected.add(modules[file])
        try:
            module = ast.parse(read(tree, file))
        except SyntaxError:
            continue
        contracts[file] = declarations(module)
        visit(module.body, modules[file], file)
    return symbols, frozenset(protected), contracts


def added_functions(ctx: Context, revision: Revision) -> dict[str, tuple[str, int]]:
    """Map new callables to trace entry lines, which include leading decorators."""
    entries = {}
    for target in ctx.targets:
        if target.old or not target.new or target.record:
            continue
        path = target.new.file
        name = f"{revision.modules[path]}.{target.function}"
        line = revision.symbols.get(path, {}).get(name)
        if line is not None:
            entries[f"{path}:{target.function}"] = (path, line)
    return entries


def _rank(tree, files, symbols, names, known):
    scores = []
    for path in files:
        if Path(path).name in ("conftest.py", "__init__.py"):
            continue
        if not context._is_test(path) and not re.search(r"(?i)(?:^|/)(?:spec|checks?)[s_]", path):
            continue
        try:
            words = Counter(re.findall(r"\w+", read(tree, path)))
        except (OSError, UnicodeError, SyntaxError):
            continue
        score = sum(min(words[s], 3) for s in symbols)
        score += sum(3 * (n in Path(path).stem) + bool(words[n]) for n in names)
        if path in known:
            score += 10
        if score:
            scores.append((-score, path))
    return tuple(path for _, path in sorted(scores)[:3])


def revisions(repo: Path, ctx: Context, trees: list[Path]) -> tuple[Revision, Revision]:
    """Keep exact hunk boundaries. A pure deletion has no executable new lines."""
    paths = git(repo, "diff", "--name-only", "-z", "--no-renames", ctx.old, ctx.new)
    changed = {p.decode("utf-8", "surrogateescape") for p in paths.split(b"\0") if p}
    modules = [{p: m.name for p, m in ctx.modules[sha].items()} for sha in (ctx.old, ctx.new)]
    edits = ({}, {})
    symbols = {t.function.rsplit(".", 1)[-1] for t in ctx.targets}
    known = {s.file for t in ctx.targets for s in t.tests}
    for path in sorted(changed & (modules[0].keys() | modules[1].keys())):
        if context._is_test(path):
            continue
        patch = git(
            repo,
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            "--unified=0",
            ctx.old,
            ctx.new,
            "--",
            path,
        )
        for index in (0, 1):
            if path not in modules[index]:
                continue
            blocks = edits[index][path] = []
            for hunk in _HUNK.findall(patch):
                line, size = map(int, (hunk[2 * index], hunk[2 * index + 1] or b"1"))
                if size:
                    blocks.append((line, line + size - 1))

    def build(i, sha):
        names = {Path(f).stem for f in edits[i]} - {"__init__"}
        related = _rank(trees[i], modules[i], symbols, names, known)
        definitions, protected, contracts = _symbols(trees[i], modules[i], edits[i])
        return Revision(sha, modules[i], edits[i], related, definitions, protected, contracts)

    return build(0, ctx.old), build(1, ctx.new)


def _definitions(tree, path, blocks):
    """Select the outer class or function, with decorators and unabridged body."""
    source = read(tree, path)
    try:
        module = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines(keepends=True)
    selections = []
    for node in module.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        if any(start <= end and node.end_lineno >= begin for begin, end in blocks):
            selections.append("".join(lines[start - 1 : node.end_lineno]))
    return selections


def material(ctx, trees, sides, explanation, problem, examples):
    changes = {}
    for label, tree, rev in zip(("old", "new"), trees, sides, strict=True):
        changes[label] = {
            path: {
                "module": rev.modules[path],
                "blocks": blocks,
                "definitions": _definitions(tree, path, blocks),
            }
            for path, blocks in rev.blocks.items()
        }
    return {
        "explanation": explanation,
        **({"problem": problem} if problem else {}),
        "diff": ctx.diff,
        "changes": changes,
        "callers": [asdict(s) for t in ctx.targets for s in t.call_sites],
        "tests": {path: read(trees[1], path) for path in examples},
    }
