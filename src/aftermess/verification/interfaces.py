"""Match an old rejection to an actual change of the exercised interface."""

import ast
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Declaration:
    start: int
    end: int
    entry: int
    annotation: ast.expr | None = None


def _name(node):
    return getattr(node, "attr", getattr(node, "id", ""))


def declarations(module):
    """Index signatures in both trees, including unchanged declarations for subtraction."""
    index = {}

    def visit(node, owner="", entry=0):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = f"{owner}.{node.name}".lstrip(".")
            entry = min([node.lineno] + [d.lineno for d in node.decorator_list])
            if isinstance(node, ast.ClassDef):
                for field in node.body:
                    if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name):
                        index["field", owner, field.target.id] = Declaration(
                            field.lineno, field.annotation.end_lineno, entry, field.annotation
                        )
            else:
                for arg in (*node.args.args, *node.args.kwonlyargs):
                    index["keyword", owner, arg.arg] = Declaration(
                        arg.lineno, arg.end_lineno, entry
                    )
        if isinstance(node, ast.Call) and _name(node.func) in {
            "add_argument",
            "add_option",
            "option",
        }:
            for arg in node.args:
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.startswith("-")
                ):
                    index["option", owner, arg.value] = Declaration(
                        arg.lineno, arg.end_lineno, entry
                    )
        for child in ast.iter_child_nodes(node):
            visit(child, owner, entry)

    visit(module)
    return index


def _choices(annotation):
    if isinstance(annotation, ast.Subscript) and _name(annotation.value) == "Literal":
        value = annotation.slice
        nodes = value.elts if isinstance(value, ast.Tuple) else [value]
        if all(isinstance(n, ast.Constant) for n in nodes):
            return {n.value for n in nodes}
    return set()


def _widened(before, after, value):
    if not isinstance(value, ast.Constant):
        return False
    previous = _choices(before.annotation)
    if not previous or value.value in previous:
        return False
    return value.value in _choices(after.annotation) or (
        type(value.value) in {str, int, bool, float}
        and _name(after.annotation) == type(value.value).__name__
    )


def _rejection(old):
    message = old.get("message") or ""
    if old.get("exception") == "TypeError":
        match = re.fullmatch(
            r"([\w.]+)\(\) got an unexpected keyword argument ['\"](\w+)['\"]", message
        )
        if match:
            return ("keyword", *match.groups())
    if old.get("exception") == "ValidationError":
        match = re.match(r"1 validation error for ([\w.]+)\s*\n(\w+)\s*\n", message)
        if match:
            if re.search(r"\btype=(?:extra_forbidden|value_error\.extra)\b", message):
                return ("field", *match.groups())
            if re.search(r"\btype=(?:literal_error|value_error\.const)\b", message):
                return ("choice", *match.groups())
    options = set(old.get("rejected_options", ()))
    if len(options) == 1 and old.get("exception") in {
        "SystemExit",
        "AssertionError",
        "CalledProcessError",
        "NoSuchOption",
    }:
        return ("option", "", options.pop())
    return None


def _arguments(tree, owner, name, line):
    """Check the failing call site, not another mention elsewhere in the test."""
    receiver = owner.removesuffix(".__init__").rsplit(".", 1)[-1]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.lineno <= line <= node.end_lineno:
            continue
        if _name(node.func) != receiver:
            continue
        for arg in node.keywords:
            if arg.arg == name:
                yield arg.value
            elif arg.arg is None and isinstance(arg.value, ast.Dict):
                for key, value in zip(arg.value.keys, arg.value.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == name:
                        yield value


def match(old, new, path, before, after, test):
    """Require a typed failure, matching input and a newly exercised declaration."""
    rejection = _rejection(old)
    if not rejection or not test:
        return None
    kind, owner, name = rejection
    tree = ast.parse(test.source)
    if kind == "option":
        if not any(
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and n.value.split("=", 1)[0] == name
            for n in ast.walk(tree)
        ):
            return None
    else:
        frames = old.get("frames") or []
        if not frames or frames[-1]["file"] != test.path:
            return None
        arguments = list(_arguments(tree, owner, name, frames[-1]["line"]))
        if len(arguments) != 1:
            return None
    previous = before.interfaces.get(path, {})
    found = []
    for key, decl in after.interfaces.get(path, {}).items():
        group, target, label = key
        if label != name:
            continue
        if group == "field" and kind == "keyword" and owner.endswith(".__init__"):
            if target != owner.removesuffix(".__init__"):
                continue
        elif group != ("field" if kind == "choice" else kind) or owner and target != owner:
            continue
        if kind == "choice":
            if key not in previous or not _widened(previous[key], decl, arguments[0]):
                continue
        elif key in previous:
            continue
        if not any(decl.start <= b and decl.end >= a for a, b in after.blocks[path]):
            continue
        if group == "keyword":
            if decl.entry not in new.get("entered", {}).get(path, ()):
                continue
        elif not any(
            filename == path and a <= decl.end and b >= decl.start
            for filename, a, b in new.get("blocks", ())
        ):
            continue
        found.append(f"{after.modules[path]}.{target or '<module>'}:{group}:{name}")
    return found[0] if len(found) == 1 else None
