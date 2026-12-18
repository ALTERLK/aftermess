"""Build inert signatures from both snapshots and repair only argument placement."""

import ast
import inspect
import json
import textwrap
from dataclasses import replace
from functools import lru_cache

from .schema import Context, Definition, Probe

P = inspect.Parameter


class Rejected(ValueError):
    """No single call shape binds to all the definitions that will run."""


def _parameter(arg, kind, required=True):
    return P(arg.arg, kind, default=P.empty if required else None, annotation=arg.annotation)


def _signature(args, bound):
    positional = (*args.posonlyargs, *args.args)
    parameters = [
        _parameter(
            a,
            P.POSITIONAL_ONLY if i < len(args.posonlyargs) else P.POSITIONAL_OR_KEYWORD,
            i < len(positional) - len(args.defaults),
        )
        for i, a in enumerate(positional)
        if i or not bound
    ]
    if args.vararg:
        parameters.append(_parameter(args.vararg, P.VAR_POSITIONAL))
    for a, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        parameters.append(_parameter(a, P.KEYWORD_ONLY, default is None))
    if args.kwarg:
        parameters.append(_parameter(args.kwarg, P.VAR_KEYWORD))
    return inspect.Signature(parameters)


def _data_class(node):
    """Handle local data classes. An inherited initializer cannot be inferred from one body."""
    if node.bases:
        return None
    decorator = next((d for d in node.decorator_list if _name(d) == "dataclass"), None)
    if decorator is None or _option(decorator, "init", True) is False:
        return None
    named = _option(decorator, "kw_only", False)
    parameters = []
    for decl in node.body:
        if not isinstance(decl, ast.AnnAssign) or not isinstance(decl.target, ast.Name):
            continue
        annotation = decl.annotation
        if _name(annotation) == "KW_ONLY":
            named = True
            continue
        if _name(annotation) == "ClassVar":
            continue
        val = decl.value
        field = val if isinstance(val, ast.Call) and _name(val) == "field" else None
        if _option(field, "init", True) is False:
            continue
        required = val is None or (
            field and not any(k.arg in {"default", "default_factory"} for k in field.keywords)
        )
        kind = P.KEYWORD_ONLY if _option(field, "kw_only", named) else P.POSITIONAL_OR_KEYWORD
        parameters.append(
            P(decl.target.id, kind, default=P.empty if required else None, annotation=annotation)
        )
    try:
        return inspect.Signature(sorted(parameters, key=lambda p: p.kind))
    except ValueError:
        return None


def _name(node):
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Subscript):
        node = node.value
    return getattr(node, "id", getattr(node, "attr", None))


def _option(call, name, default):
    if isinstance(call, ast.Call):
        for k in call.keywords:
            if k.arg == name and isinstance(k.value, ast.Constant):
                return k.value.value
    return default


@lru_cache(maxsize=512)
def _node(definition):
    try:
        return ast.parse(textwrap.dedent(definition.source)).body[0]
    except (SyntaxError, IndexError):
        return None


def _unbound(definition):
    return any(
        _name(d) in {"staticmethod", "classmethod"}
        for d in getattr(_node(definition), "decorator_list", ())
    )


@lru_cache(maxsize=512)
def signature(definition: Definition, method: bool):
    """Do not import a revision, execute a decorator or evaluate defaults or annotations."""
    node = _node(definition)
    if isinstance(node, ast.ClassDef):
        init = next(
            (
                member
                for member in node.body
                if isinstance(member, ast.FunctionDef) and member.name == "__init__"
            ),
            None,
        )
        if not init:
            return _data_class(node)
        return _signature(init.args, True)
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    decorators = {_name(d) for d in node.decorator_list}
    return _signature(node.args, method and "staticmethod" not in decorators)


def accepts(annotation, value, *, unknown=False):
    """Permit unknown annotations only when checking explicit requests."""
    if annotation is None or isinstance(value, dict) and any(k.startswith("$") for k in value):
        return True
    if isinstance(annotation, ast.Constant):
        if isinstance(annotation.value, str):
            try:
                return accepts(
                    ast.parse(annotation.value, mode="eval").body, value, unknown=unknown
                )
            except (SyntaxError, RecursionError):
                return unknown
        return annotation.value == value
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return accepts(annotation.left, value, unknown=unknown) or accepts(
            annotation.right, value, unknown=unknown
        )
    base = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    name = getattr(base, "attr", getattr(base, "id", ""))
    if isinstance(annotation, ast.Subscript):
        items = getattr(annotation.slice, "elts", [annotation.slice])
        if name == "Literal":
            return any(
                isinstance(a, ast.Constant) and type(a.value) is type(value) and a.value == value
                for a in items
            )
        if name in {"Union", "Optional"}:
            return (name == "Optional" and value is None) or any(
                accepts(a, value, unknown=unknown) for a in items
            )
        if name == "Annotated" and items:
            return accepts(items[0], value, unknown=unknown)
    if name in {"Any", "object"}:
        return True
    accepted = {
        "str": (str,),
        "int": (int,),
        "bool": (bool,),
        "float": (int, float),
        "list": (list,),
        "List": (list,),
        "Sequence": (str, list),
        "dict": (dict,),
        "Dict": (dict,),
        "Mapping": (dict,),
        "MutableMapping": (dict,),
        "Iterable": (str, list, dict),
        "NoneType": (type(None),),
    }
    return type(value) in accepted[name] if name in accepted else unknown


def _spelling(name):
    return name.replace("_", "").casefold()


def _move(sig, args, kwargs):
    """Offer a spelling fix or move an argument to its declared position or keyword."""
    args, kwargs = list(args), dict(kwargs)
    params = sig.parameters
    positional = [
        p.name for p in params.values() if p.kind in (P.POSITIONAL_ONLY, P.POSITIONAL_OR_KEYWORD)
    ]
    kinds = {p.kind for p in params.values()}
    if P.VAR_KEYWORD not in kinds:
        for name in list(kwargs.keys() - params.keys()):
            matches = [k for k in params if _spelling(k) == _spelling(name)]
            if len(matches) == 1 and matches[0] not in kwargs:
                kwargs[matches[0]] = kwargs.pop(name)
    for name in positional[len(args) :]:
        if name not in kwargs or params[name].kind != P.POSITIONAL_ONLY:
            break
        args.append(kwargs.pop(name))
    if len(args) > len(positional) and P.VAR_POSITIONAL not in kinds:
        extras = args[len(positional) :]
        free = [p for p in params.values() if p.kind == P.KEYWORD_ONLY and p.name not in kwargs]
        required = [p for p in free if p.default is P.empty]
        destinations = required if len(required) == len(extras) else free
        if len(destinations) == len(extras):
            kwargs.update((p.name, v) for p, v in zip(destinations, extras, strict=True))
            del args[len(positional) :]
    return args, kwargs


def _checked(sig, args, kwargs):
    # A keyword sharing a positional-only name belongs to **kwargs, even if
    # earlier positional parameters have defaults. Never bind it to that slot.
    names = {
        name
        for name in kwargs
        if name in sig.parameters and sig.parameters[name].kind == P.POSITIONAL_ONLY
    }
    if names:
        if not any(p.kind == P.VAR_KEYWORD for p in sig.parameters.values()):
            raise TypeError("Unexpected keyword for a positional-only parameter")
        kwargs = {k: v for k, v in kwargs.items() if k not in names}
    return sig.bind(*args, **kwargs)


def bind(signatures, args, kwargs):
    """Keep a valid call verbatim. Never guess missing values or discard supplied data."""
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise Rejected("Malformed call arguments")
    signatures = [s for s in signatures if s is not None]

    def validate(a, k):
        return [_checked(s, a, k) for s in signatures]

    try:
        bindings = validate(args, kwargs)
    except TypeError as exc:
        solutions = {}
        for sig in signatures:
            a, k = _move(sig, args, kwargs)
            try:
                possible = validate(a, k)
            except TypeError:
                continue
            solutions[json.dumps([a, k], sort_keys=True)] = (a, k, possible)
        if len(solutions) != 1:
            raise Rejected(str(exc)) from exc
        ((args, kwargs, bindings),) = solutions.values()
    mismatch = False
    if bindings:
        current = bindings[-1]
        mismatch = any(
            not accepts(current.signature.parameters[key].annotation, v, unknown=True)
            for key, v in current.arguments.items()
            if current.signature.parameters[key].kind not in (P.VAR_KEYWORD, P.VAR_POSITIONAL)
        )
    return args, kwargs, mismatch


def _definitions(members, old, new, name):
    """Look up supporting methods without relying on a changed file list."""
    return tuple(
        members.get((d.file, name), (None, None))[side] if d else None
        for side, d in enumerate((old, new))
    )


def prepare(probe: Probe, ctx: Context, target, options: dict) -> Probe:
    """Check every step, including implicit instance creation, before starting either run."""
    plan = probe.plan
    if plan.adapter == "cli":
        return probe
    members = ctx.members
    resources = {r.id: r for r in ctx.resources}
    receiver = plan.receiver
    owner, _, method = target.function.rpartition(".")
    definitions = (target.old, target.new)
    mismatch = False
    injected = {}
    for callback in options.get("callbacks", []):
        for step in callback["locations"]:
            injected.setdefault(step, set()).add(callback["id"].rsplit(".", 2)[-2])

    def call(data, definitions, bound, index=-1, *, constructor=False):
        nonlocal mismatch
        args, kwargs = data.get("args", []), data.get("kwargs", {})
        supplied = injected.get(index, set()) - kwargs.keys() if constructor else set()
        params = {**kwargs, **{k: {} for k in supplied}}
        split = options.get("split")
        writing = split is not None and 0 <= index < split
        sides = definitions[:1] if writing else definitions
        signatures = [signature(d, bound) for d in sides if d]
        a, k, invalid = bind(signatures, args, params)
        mismatch |= invalid
        if supplied - k.keys():
            raise Rejected("External callbacks require named parameters")
        k = {name: v for name, v in k.items() if name not in supplied}
        if args == a and kwargs == k:
            return data
        return {**data, "args": a, "kwargs": k}

    def instance(data, index):
        if not owner or method == "__init__" or all(_unbound(d) for d in definitions if d):
            return data
        init = _definitions(members, *definitions, owner + ".__init__")
        updated = call(data or {}, init, True, index, constructor=True)
        return updated or data

    if plan.adapter not in {"scenario", "http"}:
        receiver = instance(receiver, None)
    args, kwargs = probe.args, probe.kwargs
    if plan.adapter == "http":
        call({}, definitions, bool(owner))
    elif plan.adapter not in {"sequence", "scenario"}:
        checked = call({"args": args, "kwargs": kwargs}, definitions, bool(owner))
        args, kwargs = checked["args"], checked["kwargs"]
    else:
        refs = {}
        args = []
        for index, step in enumerate(probe.args):
            op = step.get("op", "call")
            if op == "upgrade":
                refs.clear()
            elif op == "new":
                r = resources[step["class"]]
                refs[step["save"]] = r
                methods = members.get((r.file, r.name + ".__init__"), ())
                step = call(step, methods, True, index, constructor=True)
            elif op == "method":
                r = refs[step["on"]]
                methods = members.get((r.file, r.name + "." + step["method"]), ())
                step = call(step, methods, True, index)
            elif op == "call":
                if plan.adapter == "scenario" and "on" not in step:
                    instance(None, index)
                fns = definitions
                if "method" in step:
                    fns = _definitions(members, *definitions, owner + "." + step["method"])
                step = call(step, fns, bool(owner), index)
            elif op == "http":
                key = options["entries"][str(index)]["id"]
                factory = next(e for e in ctx.entries if e.id == key)
                call({}, (factory.old, factory.new), "." in factory.function, index)
            args.append(step)
    return replace(
        probe,
        plan=replace(plan, receiver=receiver),
        args=args,
        kwargs=kwargs,
        type_mismatch=mismatch,
    )
