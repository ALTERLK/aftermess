"""Reconstruct straight-line examples without importing or executing caller code."""

import ast
import json
import textwrap
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace

from .schema import Plan, _validate_json


def _literal(node, env):
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.List):
        return [_literal(v, env) for v in node.elts]
    if isinstance(node, ast.Dict):
        return {
            _literal(k, env): _literal(v, env) for k, v in zip(node.keys, node.values, strict=True)
        }
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        args, kwargs = _arguments(node, env)
        if name == "dict" and not args:
            return kwargs
        if (
            name == "json.dumps"
            and len(args) == 1
            and kwargs.keys() <= {"ensure_ascii", "sort_keys"}
        ):
            return json.dumps(args[0], **kwargs)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _literal(node.left, env), _literal(node.right, env)
        if isinstance(a, str) and isinstance(b, str) and len(a) + len(b) <= 65536:
            return a + b
    if isinstance(node, (ast.Constant, ast.UnaryOp)):
        val = ast.literal_eval(node)
        if val is None or type(val) in (str, float, int, bool):
            return val
    raise ValueError("Expression requires runtime evaluation")


def _arguments(call, env):
    if any(k.arg is None for k in call.keywords):
        raise ValueError
    args = [_literal(a, env) for a in call.args]
    kwargs = {k.arg: _literal(k.value, env) for k in call.keywords}
    _validate_json([args, kwargs])
    return args, kwargs


def _observe(t):
    for definition in (t.new, t.old):
        if definition and ("print(" in definition.source or ".write(" in definition.source):
            return "stdout"
    return "return"


def _arms(stmt):
    """Keep alternatives separate, including exception handlers and loop exits."""
    if isinstance(stmt, ast.Match):
        for case in stmt.cases:
            yield case.body
        return
    yield stmt.body
    if isinstance(stmt, (ast.Try, ast.TryStar)):
        for handler in stmt.handlers:
            yield handler.body
        if stmt.finalbody:
            yield stmt.finalbody
    if getattr(stmt, "orelse", None):
        yield stmt.orelse


def _block(tree, file, references, origin, methods, constants=None, prefix=None):
    """Track local values and receiver histories only within a single lexical block."""
    env, constructors, history = dict(constants or {}), {}, defaultdict(list)
    direct = defaultdict(list)
    if prefix is not None:
        env, constructors, history, direct = deepcopy(prefix)
    if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in (*tree.args.args, *tree.args.posonlyargs, *tree.args.kwonlyargs):
            env.pop(arg.arg, None)
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inherited = {k: v for k, v in env.items() if k.isupper()}
            yield from _block(stmt, file, references, origin, methods, inherited)
            continue
        if isinstance(
            stmt,
            (
                ast.If,
                ast.Try,
                ast.TryStar,
                ast.For,
                ast.While,
                ast.With,
                ast.Match,
                ast.AsyncWith,
                ast.AsyncFor,
            ),
        ):
            if origin == "replay:unchanged":
                # A simple test preserves the history up to the fork. For other
                # blocks only use calls we can reconstruct inside a single arm.
                current = None
                if isinstance(stmt, ast.If) and not any(
                    isinstance(n, (ast.NamedExpr, ast.Call)) for n in ast.walk(stmt.test)
                ):
                    current = env, constructors, history, direct
                for body in _arms(stmt):
                    branch = ast.Module(body=body, type_ignores=[])
                    yield from _block(branch, file, references, origin, methods, prefix=current)
            # Do not splice branches or assume any iteration count.
            env.clear()
            history.clear()
            direct.clear()
            constructors.clear()
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            owner = func.value if isinstance(func, ast.Attribute) else None
            receiver_name = owner.id if isinstance(owner, ast.Name) else None
            if node.lineno not in references and receiver_name not in constructors:
                continue
            matched = references.get(node.lineno, {}).get(ast.unparse(node), [])
            try:
                args, kwargs = _arguments(node, env)
                current = {"args": args, "kwargs": kwargs}
                for target in matched:
                    receiver = None
                    steps = []
                    name = target.function
                    if "." not in name and origin == "replay:unchanged":
                        steps = direct[target.id].copy()
                        direct[target.id].append(current)
                    if "." in name and not name.endswith(".__init__"):
                        if isinstance(owner, ast.Call):
                            cargs, ckw = _arguments(owner, env)
                            receiver = {"args": cargs, "kwargs": ckw}
                        elif receiver_name and receiver_name in constructors:
                            receiver = constructors[receiver_name]
                            steps = history[receiver_name]
                            if receiver is None or any(
                                s["method"] not in methods.get(name.rpartition(".")[0], ())
                                for s in steps
                            ):
                                continue
                        else:
                            continue
                    if steps:
                        if len(steps) >= 32:
                            continue
                        calls = [
                            {
                                k: v
                                for k, v in step.items()
                                if k != "method" or v != getattr(func, "attr", None)
                            }
                            for step in steps
                        ] + [current]
                        plan = Plan(target.id, adapter="sequence", args=calls, receiver=receiver)
                    else:
                        plan = Plan(
                            target.id, adapter="direct", args=args, kwargs=kwargs, receiver=receiver
                        )
                    yield replace(
                        plan, origin=f"{origin}:{file}:{node.lineno}", observe=_observe(target)
                    )
                if receiver_name in constructors:
                    history[receiver_name].append({**current, "method": func.attr})
            except (KeyError, ValueError, TypeError, RecursionError):
                for target in matched:
                    direct.pop(target.id, None)
                if receiver_name in constructors:
                    constructors[receiver_name] = None
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for dest in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                if not isinstance(dest, ast.Name):
                    continue
                name = dest.id
                constructors.pop(name, None)
                env.pop(name, None)
                history.pop(name, None)
                try:
                    if isinstance(stmt.value, ast.Call):
                        args, kwargs = _arguments(stmt.value, env)
                        constructors[name] = {"args": args, "kwargs": kwargs}
                    env[name] = _literal(stmt.value, env)
                except (KeyError, ValueError, TypeError, RecursionError):
                    pass


def collect(targets, old, before, after, unchanged):
    """Prefer unchanged files. Keep prior call forms before examples from changed tests."""
    by_file = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    methods = defaultdict(set)
    for target in targets:
        owner, _, leaf = target.function.rpartition(".")
        if owner:
            methods[owner].add(leaf)
            for source, side in ((before, target.old), (after, target.new)):
                if side:
                    for cls in source[side.file].body:
                        if isinstance(cls, ast.ClassDef) and cls.name == owner:
                            methods[owner].update(
                                m.name
                                for m in cls.body
                                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                            )
        for site in (*target.call_sites, *target.tests):
            if site.file in unchanged:
                rank = 0
            else:
                rank = 1 if site.revision == old else 2
            refs = by_file[rank, site.file][site.line][site.expression]
            if target not in refs:
                refs.append(target)
    for (rank, file), references in sorted(by_file.items()):
        tree = (before if rank == 1 else after)[file]
        origin = ("replay:unchanged", "replay:old", "replay:new")[rank]
        yield from _block(tree, file, references, origin, methods)


def _shape(args, kwargs):
    return len(args), frozenset(kwargs)


def legacy(ctx, examples=None):
    """Project examples onto actual older calls, dropping only newly added options."""
    by_id = {t.id: t for t in ctx.targets}
    groups = defaultdict(list)
    for p in ctx.replays if examples is None else examples:
        t = by_id[p.target]
        if (
            not t.old
            or not t.new
            or p.adapter != "direct"
            or (examples is None and not p.origin.startswith("replay:new:"))
            or t.old.signature == t.new.signature
        ):
            continue
        old, new = (ast.parse(textwrap.dedent(d.source)).body[0].args for d in (t.old, t.new))
        names = [a.arg for a in (*old.posonlyargs, *old.args)]
        added = [a.arg for a in (*new.posonlyargs, *new.args)]
        if added[: len(names)] != names or old.vararg or old.kwarg:
            continue
        offset = int(names[:1] in (["self"], ["cls"]))
        width = len(names) - offset
        keys = set(names) | {a.arg for a in old.kwonlyargs}
        options = set(added[len(added) - len(new.defaults) :]) | {
            a.arg for a, v in zip(new.kwonlyargs, new.kw_defaults, strict=True) if v is not None
        }
        if (
            len(p.args) > len(added) - offset
            or not p.kwargs.keys() - keys <= options
            or not set(added[len(names) : len(p.args) + offset]) <= options
        ):
            continue
        args = p.args[:width]
        kwargs = {key: v for key, v in p.kwargs.items() if key in keys}
        if args == p.args and kwargs == p.kwargs:
            continue
        old_calls = [
            ast.parse(s.expression, mode="eval").body
            for s in (*t.call_sites, *t.tests)
            if s.revision == ctx.old
        ]
        if not any(
            _shape(args, kwargs) == _shape(c.args, {k.arg: None for k in c.keywords})
            for c in old_calls
        ):
            continue
        example = replace(
            p, args=args, kwargs=kwargs, mutations=(), origin="legacy:" + (p.origin or "ordinary")
        )
        yield example
        if examples is None:
            groups[p.target, _shape(args, kwargs)].append(example)
    # Vary a single field between adjacent examples of the same calling convention.
    for group in groups.values():
        for a, b in zip(group, group[1:], strict=False):
            if a.receiver != b.receiver:
                continue
            for key in range(len(a.args)):
                if type(a.args[key]) is type(b.args[key]) and a.args[key] != b.args[key]:
                    args = a.args.copy()
                    args[key] = b.args[key]
                    yield replace(a, args=args, origin="variant:" + a.origin)
            for key in a.kwargs:
                if type(a.kwargs[key]) is type(b.kwargs[key]) and a.kwargs[key] != b.kwargs[key]:
                    yield replace(
                        a, kwargs={**a.kwargs, key: b.kwargs[key]}, origin="variant:" + a.origin
                    )


def recover(ctx, examples):
    """Replay historical receiver shapes with real objects initialized by a scenario."""
    classes = {r.id: r for r in ctx.resources}
    shapes = defaultdict(set)
    for t in ctx.targets:
        if t.old and t.function.endswith(".__init__"):
            owner = t.old.file, t.function.rpartition(".")[0]
            for site in (*t.call_sites, *t.tests):
                if site.revision == ctx.old:
                    node = ast.parse(site.expression, mode="eval").body
                    if isinstance(node, ast.Call):
                        shapes[owner].add(_shape(node.args, {k.arg: None for k in node.keywords}))
    constructors = defaultdict(list)
    for p in examples:
        if p.adapter != "scenario":
            continue
        for i, step in enumerate(p.args):
            if (
                not isinstance(step, dict)
                or step.get("op") != "new"
                or not isinstance(step.get("class"), str)
            ):
                continue
            cl = classes.get(step.get("class"))
            if (
                not cl
                or not step.get("save")
                or not isinstance(step.get("kwargs", {}), dict)
                or not isinstance(step.get("args", []), list)
            ):
                continue
            owner = cl.file, cl.name
            if _shape(step.get("args", []), step.get("kwargs", {})) in shapes[owner]:
                constructors[owner].append((p, i))
    for target in ctx.targets:
        if not target.old or not target.new or target.function.endswith(".__init__"):
            continue
        owner = target.old.file, target.function.rpartition(".")[0]
        for p, i in constructors[owner][:3]:
            for site in (*target.call_sites, *target.tests):
                call = ast.parse(site.expression, mode="eval").body
                try:
                    args, kwargs = _arguments(call, {})
                except (ValueError, TypeError, KeyError, RecursionError):
                    continue
                action = {"op": "call", "on": p.args[i]["save"], "args": args, "kwargs": kwargs}
                yield Plan(
                    target.id,
                    adapter="scenario",
                    args=[*p.args[: i + 1], action],
                    env=p.env,
                    stubs=p.stubs,
                    origin=f"adapted:{site.file}:{site.line}",
                    observe=_observe(target),
                )
