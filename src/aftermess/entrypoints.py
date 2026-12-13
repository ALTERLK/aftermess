"""Find public callers shared by both snapshots and keep dispatch data separate from code."""

import ast
import textwrap
from collections import defaultdict
from dataclasses import replace
from pathlib import PurePosixPath

from .schema import Entry, Plan
from .signatures import accepts, signature


def _commands(tree):
    """Only scripts with a real main guard are eligible for command-line dispatch."""
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            test = node.test
            if (
                len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and {ast.unparse(test.left), ast.unparse(test.comparators[0])}
                == {"__name__", "'__main__'"}
            ):
                return True
    return False


def _options(tree):
    args = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("add_argument", "add_parser"):
                args.append(ast.unparse(node)[:250])
    return tuple(args[:32])


def _route(fn):
    for d in fn.decorator_list:
        if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)):
            continue
        verb = d.func.attr.upper()
        if verb not in {
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "HEAD",
            "OPTIONS",
            "ROUTE",
            "API_ROUTE",
        }:
            continue
        kwargs = {k.arg: k.value for k in d.keywords}
        url = d.args[0] if d.args else kwargs.get("path")
        if (
            not isinstance(url, ast.Constant)
            or not isinstance(url.value, str)
            or not url.value.startswith("/")
        ):
            continue
        if verb in {"ROUTE", "API_ROUTE"}:
            methods = kwargs.get("methods")
            verbs = [
                e.value.upper()
                for e in getattr(methods, "elts", [])
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ] or ["GET"]
        else:
            verbs = [verb]
        for method in verbs:
            yield method, url.value


def _owners(revision, trees):
    """Index enclosing functions by file and source line, including local definitions."""
    owners = defaultdict(list)
    nodes = {}
    positions = {(d.file, d.line): k for k, d in revision.definitions.items()}
    for file, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = positions.get((file, node.lineno))
                if key:
                    nodes[key] = node
                    owners[file].append(
                        (node.end_lineno - node.lineno, node.lineno, node.end_lineno, key)
                    )
    for spans in owners.values():
        spans.sort()
    return owners, nodes


def _parents(revision, owners):
    parents = defaultdict(set)
    for callee, sites in revision.sites.items():
        for site in sites:
            owner = next((k for _, a, b, k in owners[site.file] if a <= site.line <= b), None)
            if owner and owner != callee:
                parents[callee].add(owner)
    # A local function may be registered as a callback rather than called by name.
    for spans in owners.values():
        for _, line, _, key in spans:
            parent = next((k for _, a, b, k in spans if a < line <= b), None)
            if parent:
                parents[key].add(parent)
    return parents


def _stored_receivers(parents, nodes, revision, trees):
    """Connect typed service objects that are installed at startup and read via attributes."""
    methods = defaultdict(list)
    for key, fn in nodes.items():
        tree = trees[revision.definitions[key].file]
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and fn in cls.body:
                methods[cls.name.replace("_", "").casefold(), fn.name].append(key)
                break
    for caller, fn in nodes.items():
        for n in ast.walk(fn):
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            owner = n.func.value
            if isinstance(owner, ast.Attribute):
                candidates = methods.get((owner.attr.replace("_", "").casefold(), n.func.attr), [])
                if len(candidates) == 1 and candidates[0] != caller:
                    parents[candidates[0]].add(caller)


def _reach(parents, seeds):
    result = defaultdict(set)
    for key, ident in seeds:
        todo = [key]
        while todo:
            name = todo.pop()
            if ident in result[name]:
                continue
            result[name].add(ident)
            todo.extend(parents[name])
    return result


def _routes(nodes, trees, revision):
    """Group literal decorated routes with the factory that registers their router."""
    routes = defaultdict(list)
    factories = {}
    for key, fn in nodes.items():
        file = revision.definitions[key].file
        for method, path in _route(fn):
            routes[file].append((method, path, key))
        if fn not in trees[file].body:
            continue
        includes = {}
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in ("include_router", "register_blueprint")
            ):
                if n.args:
                    prefix = next(
                        (
                            k.value.value
                            for k in n.keywords
                            if k.arg in ("prefix", "url_prefix")
                            and isinstance(k.value, ast.Constant)
                            and isinstance(k.value.value, str)
                        ),
                        "",
                    )
                    includes[ast.unparse(n.args[0])] = prefix
        if (
            fn.name in {"create_app", "make_app", "build_app", "app_factory", "get_app"}
            or includes
            or any(
                isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and list(_route(x))
                for x in fn.body
            )
        ):
            factories[key] = (file, includes)
    for key, (file, includes) in factories.items():
        registered = list(routes[file])
        for node in ast.walk(trees[file]):
            if not isinstance(node, ast.ImportFrom):
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if local not in includes and not any(t.startswith(local + ".") for t in includes):
                    continue
                mod = (node.module or "").replace(".", "/")
                if node.level:
                    mod = str(
                        PurePosixPath(file).parents[
                            min(node.level - 1, len(PurePosixPath(file).parents) - 1)
                        ]
                        / mod
                    )
                for route_file, rows in routes.items():
                    if route_file == file:
                        continue
                    if not any(
                        ("/" + route_file).endswith("/" + f + ".py")
                        for f in (mod, mod + "/" + alias.name)
                    ):
                        continue
                    prefix = includes.get(local, includes.get(local + ".router", ""))
                    registered.extend(
                        (method, prefix.rstrip("/") + path, k) for method, path, k in rows
                    )
        yield key, tuple(registered)


def collect(left, right, previous, current, targets):
    """A public entry must be reachable from a target and callable on both sides."""
    owners, nodes = _owners(right, current)
    by_line = {(t.new.file, t.new.line): t.id for t in targets if t.new}
    seeds = [
        (key, by_line[d.file, d.line])
        for key, d in right.definitions.items()
        if (d.file, d.line) in by_line
    ]
    parents = _parents(right, owners)
    _stored_receivers(parents, nodes, right, current)
    reach = _reach(parents, seeds)
    # Constructors and their instance methods may be connected through a stored receiver.
    for key, ident in seeds:
        cls = key.rpartition(".")[0]
        constructor = cls + ".__init__"
        if constructor in nodes and key != constructor:
            for parent in parents[constructor]:
                reach[parent].add(ident)
    common = right.definitions.keys() & left.definitions.keys()
    names = {k: k.rsplit(".", 1)[1] for k in common}
    for key in sorted(common):
        fn = nodes.get(key)
        d = right.definitions[key]
        if not fn or names[key].startswith("_"):
            continue
        name = fn.name
        if fn not in current[d.file].body:
            owner = next(
                (c for c in current[d.file].body if isinstance(c, ast.ClassDef) and fn in c.body),
                None,
            )
            if owner is None or owner.name.startswith("_"):
                continue
            name = f"{owner.name}.{fn.name}"
        ids = reach[key] - {by_line.get((d.file, d.line))}
        if ids and not list(_route(fn)):
            yield Entry("public", d.file, name, tuple(sorted(ids)), left.definitions[key], d)
    for file in sorted(current.keys() & previous.keys()):
        if not owners.get(file) or not (_commands(current[file]) and _commands(previous[file])):
            continue
        ids = {t.id for t in targets if t.new and t.new.file == file}
        for _, _, _, k in owners[file]:
            ids.update(reach[k])
        if ids:
            yield Entry("cli", file, "", tuple(sorted(ids)), options=_options(current[file]))
    for key, routes in _routes(nodes, current, right):
        if key not in common or not routes:
            continue
        d = right.definitions[key]
        ids = set(reach[key])
        for _, _, route in routes:
            ids.update(reach[route])
        # Middleware, callbacks and objects constructed at startup are indirect edges.
        modules = {d.file, *(right.definitions[k].file for _, _, k in routes)}
        ids.update(t.id for t in targets if t.new and t.new.file in modules)
        if ids:
            yield Entry(
                "http",
                d.file,
                names[key],
                tuple(sorted(ids)),
                left.definitions[key],
                d,
                routes=tuple(dict.fromkeys((method, path) for method, path, _ in routes)),
                related_routes=tuple(
                    (i, method, path) for method, path, r in routes for i in sorted(reach[r])
                ),
            )


def describe(entries, targets):
    return [
        dict(
            id=e.id,
            adapter=e.adapter,
            targets=sorted(set(e.targets) & targets),
            signature=e.new.signature if e.new else "",
            routes=e.routes,
            linked_routes=[row for row in e.related_routes if row[0] in targets],
            options=e.options,
        )
        for e in entries
        if targets.intersection(e.targets)
    ]


def option_entry(ctx, plan):
    """Recognize command arguments only for a verified zero-argument public callable."""
    if (
        plan.adapter not in {"direct", "public"}
        or plan.kwargs
        or (
            plan.receiver
            and (plan.receiver.keys() - {"args", "kwargs"} or any(plan.receiver.values()))
        )
        or not all(isinstance(a, str) for a in plan.args)
        or not any(a.startswith("-") and len(a) > 1 for a in plan.args)
    ):
        return None
    if plan.adapter == "public":
        choices = [
            e
            for e in ctx.entries
            if e.adapter == "public"
            and plan.target in e.targets
            and (plan.entry is None or e.id == plan.entry)
        ]
    else:
        choices = [t for t in ctx.targets if t.id == plan.target and plan.entry is None]
    if len(choices) != 1:
        return None
    target = choices[0]
    if any(part.startswith("_") for part in target.function.split(".")):
        return None
    if not target.old or not target.new or target.old.file != target.new.file:
        return None
    for side in (target.old, target.new):
        sig = signature(side, "." in target.function)
        if sig is None or sig.parameters:
            return None
    return next(
        (
            e
            for e in ctx.entries
            if e.adapter == "cli" and e.file == target.new.file and plan.target in e.targets
        ),
        None,
    )


def route(ctx, plan: Plan, issues):
    """Route command options and new helpers to verified shared entries."""
    if command := option_entry(ctx, plan):
        if issues is not None:
            issues.append(
                dict(
                    stage="routing",
                    target=plan.target,
                    entry=command.id,
                    reason="Command options on a parameterless callable",
                )
            )
        return replace(plan, adapter="cli", entry=command.id, receiver=None)
    t = next((t for t in ctx.targets if t.id == plan.target), None)
    if not t or t.old or plan.entry or plan.adapter in {"cli", "http", "public"}:
        return plan
    entries = [e for e in ctx.entries if plan.target in e.targets]
    if plan.adapter == "scenario" and not any(
        isinstance(s, dict) and s.get("op") == "call" for s in plan.args
    ):
        return plan
    candidates = [(_priority(e, t), e) for e in entries if e.adapter == "public"]
    for rank, e in sorted(candidates, key=lambda item: item[0]):
        if (plan.receiver or plan.adapter != "direct") and e.function.rpartition(".")[
            0
        ] != t.function.rpartition(".")[0]:
            continue
        if e.function in {"create_app", "make_app", "build_app", "app_factory", "get_app"}:
            continue
        indirect, overlap, different_module, *_ = rank
        if indirect and not overlap and different_module:
            continue
        if mapped := _redirect(e, t, plan):
            return replace(mapped, entry=e.id, origin=e.id)
    if plan.adapter == "direct" and not plan.receiver:
        scripts = [e for e in entries if e.adapter == "cli"]
        if (
            len(scripts) == 1
            and plan.args
            and all(isinstance(s, str) for s in plan.args)
            and not plan.kwargs
        ):
            return replace(
                plan, entry=scripts[0].id, adapter="cli", origin="public:" + scripts[0].id
            )
        apps = [e for e in entries if e.adapter == "http"]
        routes = [(m, p) for a in apps for i, m, p in a.related_routes if i == t.id]
        if len(apps) == 1 and not routes:
            routes = list(apps[0].routes)
        if (
            len(apps) == 1
            and len(routes) == 1
            and len(plan.args) == 1
            and isinstance(plan.args[0], dict)
            and not plan.kwargs
        ):
            verb, path = routes[0]
            slot = "query" if verb in ("GET", "HEAD") else "json"
            return replace(
                plan,
                entry=apps[0].id,
                adapter="http",
                args=[{"method": verb, "path": path, slot: plan.args[0]}],
                kwargs={},
                mutations=tuple(
                    replace(m, path=m.path.replace("args[0]", f"args[0].{slot}", 1))
                    for m in plan.mutations
                ),
                origin="public:" + apps[0].id,
            )
    if issues is not None:
        issues.append(
            {
                "stage": "routing",
                "target": t.id,
                "error": "No compatible shared public entry for this input",
            }
        )
    return plan


def _priority(entry, target):
    """Prefer callers that directly invoke the helper with the same parameter names."""
    try:
        wrapper = ast.parse(textwrap.dedent(entry.new.source)).body[0]
        helper = ast.parse(textwrap.dedent(target.new.source)).body[0]
        direct = any(
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None)) == helper.name
            for node in ast.walk(wrapper)
        )

        def params(fn):
            return {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)} - {
                "self",
                "cls",
            }

        shared = len(params(wrapper) & params(helper))
    except (SyntaxError, AttributeError):
        direct, shared = False, 0
    return not direct, -shared, entry.file != target.new.file, len(entry.new.source), entry.id


def _redirect(entry, target, plan):
    def route_call(call):
        sent = _forward(entry, target, call)
        if all(_compatible(side, sent) for side in (entry.old, entry.new)):
            return sent
        return None

    if plan.adapter == "direct":
        return route_call(replace(plan, adapter="public"))
    if plan.adapter not in {"sequence", "scenario"} or not plan.args:
        return None
    result = list(plan.args)
    mutations = list(plan.mutations)
    for i, step in enumerate(plan.args):
        if not isinstance(step, dict):
            return None
        if plan.adapter == "scenario" and step.get("op") != "call":
            continue
        args, kwargs = step.get("args", []), step.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            return None
        forwarded = route_call(replace(plan, args=args, kwargs=kwargs, mutations=()))
        if not forwarded:
            return None
        if forwarded.args != args:
            result[i] = {**step, "args": forwarded.args}
            prefix = f"args[{i}].args[0]"
            field = next(iter(forwarded.args[0]))
            mutations = [
                replace(m, path=m.path.replace(prefix, f"{prefix}.{field}", 1)) for m in mutations
            ]
    return replace(plan, args=result, mutations=tuple(mutations))


def _forward(entry, target, plan):
    """Rebuild a one-field request when the caller passes a literal subscript to the helper."""
    if len(plan.args) != 1 or plan.kwargs:
        return plan
    wrapper = ast.parse(textwrap.dedent(entry.new.source)).body[0]
    params = wrapper.args.posonlyargs + wrapper.args.args
    if params and params[0].arg in {"self", "cls"}:
        params = params[1:]
    if not params:
        return plan
    fields = set()
    for call in ast.walk(wrapper):
        if not isinstance(call, ast.Call) or not call.args:
            continue
        if (
            getattr(call.func, "attr", getattr(call.func, "id", None))
            != target.function.rsplit(".", 1)[-1]
        ):
            continue
        arg = call.args[0]
        if (
            isinstance(arg, ast.Subscript)
            and isinstance(arg.value, ast.Name)
            and arg.value.id == params[0].arg
            and isinstance(arg.slice, ast.Constant)
            and isinstance(arg.slice.value, str)
            and arg.slice.value.isidentifier()
        ):
            fields.add(arg.slice.value)
    if len(fields) != 1:
        return plan
    key = fields.pop()
    if isinstance(plan.args[0], dict) and key in plan.args[0]:
        return plan
    return replace(
        plan,
        args=[{key: plan.args[0]}],
        mutations=tuple(
            replace(m, path=m.path.replace("args[0]", f"args[0].{key}", 1)) for m in plan.mutations
        ),
    )


def _compatible(side, plan):
    try:
        args = ast.parse(textwrap.dedent(side.source)).body[0].args
    except (SyntaxError, AttributeError):
        return False
    pos = args.posonlyargs + args.args
    if pos and pos[0].arg in ("self", "cls"):
        pos = pos[1:]
    required = pos[: len(pos) - len(args.defaults)]
    named = {a.arg: a for a in args.args + args.kwonlyargs if a.arg not in {"self", "cls"}}
    return (
        (args.vararg or len(plan.args) <= len(pos))
        and (args.kwarg or set(plan.kwargs) <= named.keys())
        and all(accepts(a.annotation, v) for a, v in zip(pos, plan.args, strict=False))
        and all(accepts(named[k].annotation, v) for k, v in plan.kwargs.items() if k in named)
        and not {a.arg for a in pos[: len(plan.args)]}.intersection(plan.kwargs)
        and all(a.arg in plan.kwargs for a in required[len(plan.args) :])
        and all(
            d is not None or a.arg in plan.kwargs
            for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
        )
    )
