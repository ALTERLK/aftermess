"""Find environment reads in tracked Python files without importing their code."""

import ast
import os
import re
from pathlib import Path

from ._git import git, project_sources

PLACEHOLDER = "offline-placeholder"
_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,199}")
_CREDENTIAL = re.compile(r"key|pass(?:word|wd)?|token|secret|credential|auth|cookie|private", re.I)
_RESERVED = ("GIT_", "AFTERMESS_", "PYTHON", "LD_", "DYLD_", "BASH_", "BUNDLE_")
# No host credentials, shell initialization, or user-specific package settings.
_SYSTEM = frozenset(
    "PATH PATHEXT OS SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC PROGRAMFILES PROGRAMFILES(X86) "
    "PROCESSOR_ARCHITECTURE NUMBER_OF_PROCESSORS LANG LC_ALL TZ".split()
)


def system_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in _SYSTEM}


def allowed(name: str) -> bool:
    return bool(
        isinstance(name, str)
        and _NAME.fullmatch(name)
        and not name.upper().startswith(_RESERVED)
        and name.upper()
        not in _SYSTEM
        | {
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TMP",
            "TEMP",
            "TMPDIR",
            "VIRTUAL_ENV",
            "ENV",
        }
    )


def credential(key):
    return bool(_CREDENTIAL.search(key))


_NUMERIC_OPTION = re.compile(
    r"(?:^|_)(?:budget|limit|count|size|timeout|retries|max|min|enabled|ttl)(?:_|$)", re.I
)


def _placeholder(key, default=None, hint=""):
    # A quota or timeout may contain the same words as a credential.
    # Keep numeric options typed, without copying a literal secret into the child.
    numeric = re.fullmatch(
        r"(?:typing\.)?Optional\[(int|float|bool)\]|(int|float|bool)(?:\s*\|\s*None)?",
        hint.strip("'\""),
    )
    if numeric or isinstance(default, (int, float)):
        kind = (numeric[1] or numeric[2]) if numeric else type(default).__name__
        if credential(key) and not _NUMERIC_OPTION.search(key):
            return "0"
        if isinstance(default, (int, float)):
            return str(default)
        if isinstance(default, str):
            try:
                if kind == "bool":
                    return default if default.lower() in {"true", "false", "0", "1"} else "0"
                return str((int if kind == "int" else float)(default))
            except ValueError:
                pass
        return "0"
    if credential(key):
        return PLACEHOLDER
    if isinstance(default, str) and len(default) < 128 and re.fullmatch(r"[\w .,/-]*", default):
        return default
    if isinstance(default, (list, dict)) or hint.startswith(("list", "dict")):
        return "{}" if hint.startswith("dict") or isinstance(default, dict) else "[]"
    if key.upper().endswith(("_URL", "_URI", "_ENDPOINT")):
        return "https://offline.invalid"
    return PLACEHOLDER


def _string(node, constants):
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _string(node.left, constants), _string(node.right, constants)
        if a is not None and b is not None and len(a) + len(b) <= 200:
            return a + b
    if isinstance(node, ast.JoinedStr):
        parts = [
            _string(n.value if isinstance(n, ast.FormattedValue) else n, constants)
            for n in node.values
        ]
        if all(p is not None for p in parts) and sum(map(len, parts)) <= 200:
            return "".join(parts)
    return None


def _literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return []
    if isinstance(node, ast.Dict):
        return {}
    return None


def _settings(node):
    """Support declarative settings, including field aliases and class prefixes."""
    config = {}
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            if any(isinstance(t, ast.Name) and t.id == "model_config" for t in stmt.targets):
                config.update({kw.arg: _literal(kw.value) for kw in stmt.value.keywords})
        if isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
            for item in stmt.body:
                if isinstance(item, ast.Assign):
                    config.update(
                        {
                            t.id: _literal(item.value)
                            for t in item.targets
                            if isinstance(t, ast.Name)
                        }
                    )
    prefix = config.get("env_prefix") or ""
    for field in node.body:
        if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
            continue
        name = field.target.id
        if name.startswith("_") or name == "model_config":
            continue
        default = field.value
        alias = None
        if isinstance(default, ast.Call):
            kw = {a.arg: a.value for a in default.keywords}
            alias = _literal(kw.get("validation_alias") or kw.get("env") or kw.get("alias"))
            default = kw.get("default") or (default.args[0] if default.args else None)
        key = alias if isinstance(alias, str) else str(prefix) + name
        if not config.get("case_sensitive"):
            key = key.upper()
        yield key, _placeholder(key, _literal(default), ast.unparse(field.annotation))


def reads(tree: ast.Module) -> dict[str, str]:
    """Resolve direct reads, import aliases and module-level constant key expressions."""
    names = {"os": "os"}
    constants = {}
    result = {}

    def name(n):
        if isinstance(n, ast.Name):
            return names.get(n.id, n.id)
        if isinstance(n, ast.Attribute):
            return name(n.value) + "." + n.attr
        return ""

    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names.update({a.asname or a.name: a.name for a in n.names})
        if isinstance(n, ast.ImportFrom):
            names.update({a.asname or a.name: f"{n.module}.{a.name}" for a in n.names})
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for var in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                if isinstance(var, ast.Name):
                    constants[var.id] = _string(stmt.value, constants)
                    if name(stmt.value).startswith("os."):
                        names[var.id] = name(stmt.value)
    casts = {
        n.args[0]: name(n.func)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and n.args and name(n.func) in ("int", "bool", "float")
    }
    # A standalone setdefault initializes only the script containing it.
    # It is not an instruction to enable that script's options in other programs.
    writes = {stmt.value for stmt in ast.walk(tree) if isinstance(stmt, ast.Expr)}

    def read(node):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and name(node.value) == "os.environ"
        ):
            return node.slice, None
        if isinstance(node, ast.Call) and name(node.func) in (
            "os.getenv",
            "os.environ.get",
            "os.environ.setdefault",
        ):
            if name(node.func) == "os.environ.setdefault" and node in writes:
                return None, None
            args = {kw.arg: kw.value for kw in node.keywords}
            return (
                node.args[0] if node.args else args.get("key"),
                node.args[1] if len(node.args) > 1 else args.get("default"),
            )
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and name(node.comparators[0]) == "os.environ"
        ):
            return node.left, None
        return None, None

    # Resolve one-hop option readers at literal call sites, without importing application code.
    wrappers = {}
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        positional = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        kwonly = [a.arg for a in fn.args.kwonlyargs]
        defaults = dict(zip(reversed(positional), reversed(fn.args.defaults), strict=False))
        defaults.update(zip(kwonly, fn.args.kw_defaults, strict=True))
        for node in ast.walk(fn):
            key, default = read(node)
            if isinstance(key, ast.Name) and key.id in (*positional, *kwonly):
                wrappers.setdefault(fn.name, []).append(
                    (positional, defaults, key.id, default, casts.get(node, ""))
                )

    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef) and any(
            name(b).split(".")[-1] == "BaseSettings" for b in n.bases
        ):
            result.update(_settings(n))
        key, default = read(n)
        text = _string(key, constants)
        if text and allowed(text):
            result.setdefault(text, _placeholder(text, _literal(default), casts.get(n, "")))
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Name):
            continue
        for params, defaults, arg, fallback, hint in wrappers.get(n.func.id, ()):
            values = {
                **defaults,
                **dict(zip(params, n.args, strict=False)),
                **{k.arg: k.value for k in n.keywords if k.arg},
            }
            text = _string(values.get(arg), constants)
            if text and allowed(text):
                if isinstance(fallback, ast.Name):
                    fallback = values.get(fallback.id)
                result.setdefault(text, _placeholder(text, _literal(fallback), hint))
    return {k: v for k, v in result.items() if allowed(k)}


def placeholders(root: Path) -> dict[str, str]:
    """Scan once per clean checkout. Skip symlinks, unreadable and non-Python sources."""
    result = {}
    tracked = git(root, "ls-files", "-z").split(b"\0")
    for path in sorted(project_sources(map(os.fsdecode, tracked))):
        file = root / path
        try:
            if file.is_symlink() or not file.resolve().is_relative_to(root):
                continue
            data = file.read_bytes()
            if not any(word in data for word in (b"environ", b"getenv", b"BaseSettings")):
                continue
            found = reads(ast.parse(data, filename=str(file)))
        except (OSError, SyntaxError, ValueError, RecursionError):
            continue
        for k, v in found.items():
            result.setdefault(k, v)
    return result
