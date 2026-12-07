"""Render a fixed, dependency-free call harness with a JSON data argument."""

import ast
import json
import keyword
import textwrap
from importlib.resources import files
from pathlib import PurePosixPath

from .schema import Context, Definition, Probe, Target, _validate_json


def _name(name: str) -> None:
    if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("__"):
        raise ValueError(f"Invalid attribute: {name!r}")


def _binding(target: Target, side: Definition | None) -> dict | None:
    if not side:
        return None
    path = PurePosixPath(side.file)
    if path.is_absolute() or path.suffix != ".py" or ".." in path.parts or "\\" in side.file:
        raise ValueError("Expected a repository-relative Python source file")
    parts = list(path.with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        parts.pop(0)
    if parts[-1] == "__init__":
        parts.pop()
    if not parts:
        raise ValueError("Missing module name")
    for part in parts:
        _name(part)
    names = target.function.split(".")
    for i, part in enumerate(names):
        if i and (part == "__init__" or (part == "__call__" and i == len(names) - 1)):
            continue
        _name(part)
    if "__init__" in names[:-1]:
        # A local class inside a constructor is not an importable attribute.
        return {"local": True}
    # A public alias can point at a differently named definition on the other side.
    source = ast.parse(textwrap.dedent(side.source)).body
    if (
        len(source) == 1
        and isinstance(source[0], ast.ClassDef)
        and names == [source[0].name]
        and target.record
    ):
        return {"module": ".".join(parts), "file": side.file, "names": names}
    if len(source) != 1 or not isinstance(source[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError("Expected a function definition")
    if names[-1] != source[0].name:
        _name(source[0].name)
        names[-1] = source[0].name
    return {"module": ".".join(parts), "file": side.file, "names": names}


def _data(value) -> None:
    if isinstance(value, list):
        for item in value:
            _data(item)
    if isinstance(value, dict):
        if any(key.startswith("$") for key in value):
            if set(value) == {"$object"}:
                _attrs(value["$object"])
            elif set(value) == {"$return"}:
                _data(value["$return"])
            else:
                raise ValueError("Unknown mock data")
        else:
            for item in value.values():
                _data(item)


def _attrs(value) -> None:
    if not isinstance(value, dict):
        raise ValueError("Expected an attribute map")
    for name, item in value.items():
        _name(name)
        _data(item)


def _call(value, *, step=False, replay=False) -> int:
    keys = {"args", "kwargs", "repeat"} if step else {"args", "kwargs"}
    if replay:
        keys.add("method")
        if isinstance(value, dict) and "method" in value:
            _name(value["method"])
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError("Invalid call specification")
    if not isinstance(value.get("args", []), list) or not isinstance(value.get("kwargs", {}), dict):
        raise ValueError("Expected positional and keyword arguments")
    repeat = value.get("repeat", 1)
    if type(repeat) is not int or repeat < 1:
        raise ValueError("Invalid repeat count")
    return repeat


def render(probe: Probe, ctx: Context) -> str:
    """Bind only scanned definitions. Model data is never interpreted as Python source."""
    plan = probe.plan
    target = next((t for t in ctx.targets if t.id == plan.target), None)
    if not target:
        raise ValueError(f"Unknown target: {plan.target}")
    if plan.adapter not in {"direct", "mock", "sequence"}:
        raise ValueError("Unknown adapter")
    if plan.observe not in {"return", "stdout", "exception", "calls"}:
        raise ValueError("Unknown observation")
    values = {"args": probe.args, "kwargs": probe.kwargs}
    _validate_json([values, plan.receiver])
    _call(values)
    if plan.adapter == "sequence":
        calls = probe.args
        # Only a statically recorded receiver history can select another method.
        replay = any(
            original.origin == plan.origin
            and original.target == plan.target
            and original.args == plan.args
            and original.receiver == plan.receiver
            and len(calls) == len(original.args)
            and all(
                isinstance(call, dict) and call.get("method") == step.get("method")
                for call, step in zip(calls, original.args, strict=True)
            )
            for original in ctx.replays
            if original.adapter == "sequence"
        )
        if probe.kwargs or not calls or sum(_call(c, step=True, replay=replay) for c in calls) > 32:
            raise ValueError("A sequence requires 1–32 calls with no outer kwargs")
    else:
        calls = [values]
    receiver = plan.receiver
    if receiver is not None:
        if (
            not isinstance(receiver, dict)
            or "." not in target.function
            or target.function.endswith(".__init__")
        ):
            raise ValueError("Expected an instance method for receiver")
        if "attrs" in receiver:
            if set(receiver) != {"attrs"} or plan.adapter == "direct":
                raise ValueError("Only a mock or sequence can supply instance state")
            _attrs(receiver["attrs"])
        else:
            _call(receiver)
    if plan.adapter != "direct":
        _data([receiver, calls])
    config = {
        "bindings": {ctx.old: _binding(target, target.old), ctx.new: _binding(target, target.new)},
        "calls": calls,
        "receiver": receiver,
        "observe": plan.observe,
        "mock": plan.adapter != "direct",
    }
    data = json.dumps(config, ensure_ascii=True, allow_nan=False)
    harness = files("aftermess").joinpath("_probe.py").read_text(encoding="utf-8")
    return harness + f"\nmain({data!r})\n"
