"""Infer local boundary examples from comparisons and declarative field constraints."""

import ast
import math
import re
import textwrap
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from itertools import pairwise

from .schema import Boundary, Definition, Plan, Target, _validate_json

# A bound in an untrusted patch must not turn into a huge allocation in the planner.
_MAX_LENGTH = 65_536
_MAX_ITEMS = 1_024
_LOWER = {"gt", "ge", "min_length", "min_items"}
_UPPER = {"lt", "le", "max_length", "max_items"}


def _added(patch):
    """Track new-side line numbers, including context inside multiple hunks."""
    rows = defaultdict(set)
    file = None
    line = None
    for raw in patch.split("\n"):
        if raw.startswith("diff --git "):
            file = line = None
        elif line is None and raw.startswith("+++ "):
            path = raw[4:].split("\t")[0]
            if path.startswith('"'):
                path = ast.literal_eval("b" + path).decode("utf-8", "replace")
            file = path.removeprefix("b/")
        elif match := re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", raw):
            line = int(match[1])
        elif file and line is not None and raw.startswith(("+", " ")):
            if raw[0] == "+":
                rows[file].add(line)
            line += 1
    return rows


def _numbers(body):
    numbers = {}
    for stmt in body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            key, expr = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            key, expr = stmt.target, stmt.value
        else:
            continue
        if isinstance(key, ast.Name):
            numbers[key.id] = expr
    return numbers


def _number(node):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _number(node.operand)
        if value is not None:
            return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        if abs(node.value) < 10**12:
            return node.value
    return None


def _touched(node, changed):
    return any(line in changed for line in range(node.lineno, node.end_lineno + 1))


def _expressions(body):
    """Do not infer a bound for a parameter shadowed by an inner definition."""
    for node in body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        yield from _expressions(ast.iter_child_nodes(node))


def _thresholds(node, names):
    """Yield parameter, bound expression, direction, is-length, comparison node."""
    for expr in _expressions(node.body):
        if isinstance(expr, ast.Compare):
            for (a, b), op in zip(pairwise([expr.left, *expr.comparators]), expr.ops, strict=True):
                if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)):
                    continue
                # In a range, probe outwards at both ends. An isolated numeric
                # threshold is probed at and above the value in either spelling.
                sign = -1 if isinstance(op, (ast.Gt, ast.GtE)) else 1
                for subject, limit, direction in ((a, b, sign), (b, a, -sign)):
                    if len(expr.ops) == 1:
                        direction = 1
                    length = isinstance(subject, ast.Call) and ast.unparse(subject.func) == "len"
                    if length and len(subject.args) == 1:
                        subject = subject.args[0]
                    if isinstance(subject, ast.Name) and subject.id in names:
                        yield subject.id, limit, direction, length, expr
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Slice):
            if isinstance(expr.value, ast.Name) and expr.value.id in names and expr.slice.upper:
                yield expr.value.id, expr.slice.upper, 1, True, expr
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            if expr.func.id in {"min", "max"} and len(expr.args) == 2:
                a, b = expr.args
                for subject, limit in ((a, b), (b, a)):
                    if isinstance(subject, ast.Name) and subject.id in names:
                        yield subject.id, limit, 1 if expr.func.id == "min" else -1, False, expr


def _field(name, *values):
    for value in values:
        if not value:
            continue
        for expr in ast.walk(value):
            if isinstance(expr, ast.keyword) and expr.arg in _UPPER | _LOWER:
                direction = 1 if expr.arg in _UPPER else -1
                yield name, expr.value, direction, "_" in expr.arg, expr


def _limits(node):
    if isinstance(node, ast.ClassDef):
        for attr in node.body:
            if isinstance(attr, ast.AnnAssign) and isinstance(attr.target, ast.Name):
                yield from _field(attr.target.id, attr.annotation, attr.value)
    else:
        args = node.args
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        names = {p.arg for p in params} - {"self", "cls"}
        for param in params:
            yield from _field(param.arg, param.annotation)
        for param, default in zip(
            reversed(params), reversed(args.defaults + args.kw_defaults), strict=False
        ):
            yield from _field(param.arg, default)
        yield from _thresholds(node, names)


def _definition(file, node):
    if not node:
        return None
    params = "" if isinstance(node, ast.ClassDef) else ast.unparse(node.args)
    return Definition(file, node.lineno, f"{node.name}({params})", ast.unparse(node))


def scan(patch, targets, before, after):
    """Also discover constraints on records and changed constants used by unedited functions."""
    existing = {(t.new.file, t.new.line): t for t in targets if t.new}
    extra, bounds = [], []
    for file, changed in _added(patch).items():
        if file not in after:
            continue
        body = after[file].body
        globals_ = _numbers(body)
        previous = (
            {n.name: n for n in before[file].body if hasattr(n, "name")} if file in before else {}
        )
        for node in ast.walk(after[file]):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            target = existing.get((file, node.lineno))
            if not target and node not in body:
                continue
            numbers = globals_ | _numbers(node.body)
            for name, expr, direction, length, condition in _limits(node):
                origin = numbers.get(expr.id, expr) if isinstance(expr, ast.Name) else expr
                if not (_touched(condition, changed) or _touched(origin, changed)):
                    continue
                limit = _number(origin)
                if (
                    limit is None
                    or length
                    and not (isinstance(limit, int) and 0 <= limit <= _MAX_LENGTH)
                ):
                    continue
                if target is None:
                    old = previous.get(node.name)
                    target = Target(
                        f"local{len(extra) + 1}",
                        node.name,
                        _definition(file, old) if type(old) is type(node) else None,
                        _definition(file, node),
                        record=isinstance(node, ast.ClassDef),
                    )
                    extra.append(target)
                bound = Boundary(
                    target.id, name, limit, direction, length, f"{file}:{condition.lineno}"
                )
                if bound not in bounds:
                    bounds.append(bound)
    return extra, bounds


def _sizes(bound):
    n, sign = bound.limit, bound.direction
    if bound.length and n == 0:
        sign = 1
    near = n + sign if isinstance(n, int) else math.nextafter(n, math.inf * sign)
    far = n + sign * max(abs(n), 10)
    if bound.length:
        far = max(0, min(_MAX_LENGTH, far))
    return dict.fromkeys((n, near, far))


def _example(annotation):
    if not annotation:
        return None
    kind = ast.unparse(annotation).partition("[")[0]
    return {"int": 1, "float": 1.0, "str": "x", "bool": False, "dict": {}, "list": []}.get(kind)


def _signature(definition):
    node = ast.parse(textwrap.dedent(definition.source)).body[0]
    if isinstance(node, ast.ClassDef):
        required = {}
        for attr in node.body:
            if isinstance(attr, ast.AnnAssign) and isinstance(attr.target, ast.Name):
                value = attr.value
                if value is None or (
                    isinstance(value, ast.Call)
                    and not value.args
                    and not any(k.arg in {"default", "default_factory"} for k in value.keywords)
                ):
                    required[attr.target.id] = _example(attr.annotation)
        return [], [], required, {}
    params = node.args
    pos = [*params.posonlyargs, *params.args]
    names = [p.arg for p in pos if p.arg not in {"self", "cls"}]
    required_pos = pos[: len(pos) - len(params.defaults)]
    args = [_example(p.annotation) for p in required_pos if p.arg in names]
    kwargs = {
        p.arg: _example(p.annotation)
        for p, v in zip(params.kwonlyargs, params.kw_defaults, strict=True)
        if v is None
    }
    positional = {
        p.arg: default
        for p, default in zip(pos, [None] * len(required_pos) + params.defaults, strict=True)
        if p in params.posonlyargs
    }
    return names, args, kwargs, positional


def _resize(value, n):
    if isinstance(value, list):
        if n > _MAX_ITEMS:
            return None
        return (value or [0])[:1] * n
    if isinstance(value, dict):
        if n > _MAX_ITEMS:
            return None
        return {str(i): i for i in range(n)}
    return (value[:1] if isinstance(value, str) and value else "x") * n


def plans(ctx, examples):
    """Vary just the bound parameter, keeping the other inputs and receiver intact."""
    targets = {t.id: t for t in ctx.targets}
    seeds = {}
    for p in examples:
        if p.adapter != "sequence" and not p.claim_id:
            seeds.setdefault(p.target, p)
    for bound in ctx.boundaries:
        target = targets[bound.target]
        names, args, kwargs, positional = _signature(target.new)
        base = seeds.get(target.id, Plan(target=target.id, args=args, kwargs=kwargs))
        key = bound.parameter
        if key in positional and len(base.args) <= names.index(key):
            # An omitted positional-only parameter cannot be added as a keyword.
            # Preserve earlier literal defaults without evaluating caller code.
            missing = names[len(base.args) : names.index(key)]
            try:
                prefix = [ast.literal_eval(positional[name]) for name in missing]
                _validate_json(prefix)
            except (TypeError, ValueError, RecursionError):
                continue
            base = replace(base, args=[*base.args, *prefix, None])
        for value in _sizes(bound):
            args, kwargs = deepcopy(base.args), deepcopy(base.kwargs)
            if key in names and names.index(key) < len(args):
                dest, index = args, names.index(key)
            else:
                dest, index = kwargs, key
            current = dest[index] if isinstance(dest, list) else dest.get(index)
            if bound.length:
                value = _resize(current, value)
                if value is None:
                    continue
            dest[index] = value
            yield replace(
                base,
                args=args,
                kwargs=kwargs,
                mutations=(),
                origin=f"boundary:{bound.source}:{key}",
            )
