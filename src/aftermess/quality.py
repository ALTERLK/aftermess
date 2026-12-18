"""Checks on the evidence, independent of which behavior was promised."""

import json
import re

from .normalize import error_details, value
from .schema import Probe


def invalid_call(run):
    reason, owner = error_details(run)
    # A failed operation on a built-in value is assessed across revisions.
    if reason == "调用类型不匹配":
        return owner in (None, "SimpleNamespace")
    return reason in {"调用签名不匹配", "外部响应配置不足"} or (
        run["exception"] == "ImportError"
        and run["message"] == "Target unavailable in this revision"
    )


def _empty(item):
    if isinstance(item, (list, dict)):
        return not item or any(
            _empty(v) for v in (item.values() if isinstance(item, dict) else item)
        )
    return item is None or isinstance(item, str) and not item.strip()


def weak_input(probe: Probe, old, new):
    """A validation error alone doesn't establish that a malformed request is useful."""
    if invalid_call(old) or invalid_call(new):
        return "调用参数不匹配或模拟对象缺少属性"
    if (
        new["exception"] in {"ValidationError", "ValueError", "ArgumentError", "TypeError"}
        and not error_details(new)[1]
    ):
        if probe.type_mismatch:
            return "输入与参数注解不符，仅观察到校验错误"
        supplied = [*probe.kwargs.values(), *probe.plan.env.values()]
        if probe.plan.adapter in {"scenario", "sequence"}:
            for step in probe.args:
                if isinstance(step, dict):
                    supplied.extend(step.get("args", []))
                    supplied.extend(step.get("kwargs", {}).values())
        else:
            supplied.extend(probe.args)
        if any(_empty(x) for x in supplied):
            return "空值触发校验，缺少契约内输入的证据"
    return ""


def _shape(arg):
    """Distinguish literal text, serialized structures and structured arguments."""
    if arg is None:
        return None
    if isinstance(arg, str) and arg.lstrip().startswith(("{", "[")):
        try:
            return "json", _shape(json.loads(arg))
        except (ValueError, RecursionError):
            pass
    if isinstance(arg, dict):
        return tuple(sorted((k, _shape(v)) for k, v in arg.items()))
    if isinstance(arg, list):
        return ("list", tuple(_shape(v) for v in arg))
    return type(arg).__name__


def _inputs(probe):
    if probe.plan.adapter == "http" and probe.plan.watch:
        # Projection of the response does not affect the downstream calls observed.
        return [
            {k: v for k, v in step.items() if k != "select"} for step in probe.args
        ], probe.kwargs
    return probe.args, probe.kwargs


def call_name(q: Probe) -> tuple:
    """A dispatcher may use a single method to expose several named operations."""
    names = []
    if q.plan.entry:
        names.append(q.plan.entry)
    steps = (
        q.args
        if q.plan.adapter in {"sequence", "scenario", "http"}
        else [{"args": q.args, "kwargs": q.kwargs}]
    )
    for step in steps:
        if not isinstance(step, dict):
            continue
        args = step.get("args", [])
        method = step.get("method")
        if isinstance(method, str):
            names.append((method, step.get("path", "").partition("?")[0]))
        if len(args) >= 2 and isinstance(args[0], str) and args[0].isidentifier():
            names.append(args[0])
        for name, v in step.get("kwargs", {}).items():
            if (
                name in {"name", "operation", "method", "command", "action"}
                and isinstance(v, str)
                and v.isidentifier()
            ):
                names.append((name, v))
    return tuple(dict.fromkeys(names))


def channel(probe: Probe):
    """A control needs the same entry, operation, environment and check."""
    plan = probe.plan
    args, kwargs = _inputs(probe)
    operations = []
    if plan.adapter in {"scenario", "sequence", "http"}:
        for step in args:
            if isinstance(step, dict):
                operations.append(
                    (step.get("op"), step.get("method"), step.get("path"), step.get("repeat", 1))
                )
    return (
        plan.target,
        plan.claim_id,
        plan.adapter,
        plan.observe,
        call_name(probe),
        (plan.check.op, json.dumps(plan.check.value, sort_keys=True)) if plan.check else None,
        json.dumps(
            [plan.entry, plan.env, plan.receiver, plan.watch, plan.stubs, operations],
            sort_keys=True,
        ),
        len(args),
        tuple(sorted(kwargs)),
    )


def comparable(probe, other):
    """Comparisons of content also need the same argument representation."""
    return tuple(map(_shape, _inputs(probe))) == tuple(map(_shape, _inputs(other)))


def supplied_types(probe: Probe) -> set[str]:
    """Inspect actual payloads, excluding step metadata and absent receiver defaults."""

    def arguments(call):
        yield from call.get("args", [])
        yield from call.get("kwargs", {}).values()

    def types(v):
        if isinstance(v, dict) and any(k.startswith("$") for k in v):
            return
        yield type(v).__name__
        if isinstance(v, (dict, list)):
            for child in v.values() if isinstance(v, dict) else v:
                yield from types(child)

    values = list(arguments(probe.plan.receiver or {}))
    if probe.plan.adapter in {"scenario", "sequence", "http"}:
        for step in probe.args:
            if not isinstance(step, dict):
                continue
            values.extend(arguments(step))
            request = step.get("request", step)
            values.extend(request[k] for k in ("headers", "json", "body", "query") if k in request)
    else:
        values.extend(probe.args)
        values.extend(probe.kwargs.values())
    return {name for v in values for name in types(v)}


def type_compatible(failed: Probe, other: Probe) -> bool:
    """Only a null on the failing side can stand in for a different argument shape."""

    def matches(a, b):
        if a is None:
            return True
        if isinstance(a, tuple) and isinstance(b, tuple):
            return len(a) == len(b) and all(matches(x, y) for x, y in zip(a, b, strict=True))
        return a == b

    return matches(tuple(map(_shape, _inputs(failed))), tuple(map(_shape, _inputs(other))))


def independent(probe, other):
    return json.dumps(_inputs(probe), sort_keys=True) != json.dumps(_inputs(other), sort_keys=True)


def _content(data):
    if isinstance(data, str):
        # Treat frame-only lines as decoration. A sign on a number is still content.
        unframed = re.sub(r"(?m)^[ \t]*[+|=-]{2,}[ \t]*$", "", data)
        return re.sub(r"[\s\u2500-\u257f]+", "", unframed).casefold()
    if isinstance(data, dict):
        return {k: _content(v) for k, v in data.items()}
    if isinstance(data, (tuple, list)):
        return type(data)(_content(v) for v in data)
    return type(data), data


def presentation_only(probe, pair):
    """Ignore only whitespace, case and framing characters. Preserve actual words."""
    old, new = pair.old[0], pair.new[0]
    if old == new or old["exception"] or new["exception"] or old["exit_code"] != new["exit_code"]:
        return False
    left, right = value(old["stdout"]), value(new["stdout"])
    return type(left) is type(right) and _content(left) == _content(right)
