"""Render a fixed, dependency-free call harness with a JSON data argument."""

import ast
import json
import keyword
import re
import textwrap
from dataclasses import replace
from pathlib import PurePosixPath

from . import entrypoints, scenarios, signatures
from .runner import UPGRADE, harness
from .schema import Context, Definition, Probe, Target, _validate_json


def _name(name: str) -> None:
    if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("__"):
        raise ValueError(f"Invalid attribute: {name!r}")


def _source(ctx, revision, file):
    path = PurePosixPath(file)
    if path.is_absolute() or path.suffix != ".py" or ".." in path.parts or "\\" in file:
        raise ValueError("Expected a repository-relative Python source file")
    module = ctx.module(revision, file)
    if not module.name:
        raise ValueError("Missing module name")
    # Collected module paths are data for importlib, never Python expressions.
    # Keep the identifier allowlist for hand-built contexts and for attributes.
    if file in ctx.modules.get(revision, {}):
        if not all(module.name.split(".")) or any(c in module.name for c in "/\\\0"):
            raise ValueError("Invalid module path")
        return {"module": module.name, "file": file}
    for part in module.name.split("."):
        if part == "__main__" and module.packaged and path.name == "__main__.py":
            continue
        _name(part)
    return {"module": module.name, "file": file}


def _binding(ctx: Context, revision: str, target: Target, side: Definition | None) -> dict | None:
    if not side:
        return None
    source_file = _source(ctx, revision, side.file)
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
        return {**source_file, "names": names}
    if len(source) != 1 or not isinstance(source[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError("Expected a function definition")
    if names[-1] != source[0].name:
        _name(source[0].name)
        names[-1] = source[0].name
    return {**source_file, "names": names}


def _bindings(ctx, target):
    return {
        ctx.old: _binding(ctx, ctx.old, target, target.old),
        ctx.new: _binding(ctx, ctx.new, target, target.new),
    }


def _command_spec(ctx, entry):
    if not entry or entry.adapter != "cli":
        return None
    modules = {}
    for rev in (ctx.old, ctx.new):
        if ctx.module(rev, entry.file).packaged:
            modules[rev] = _source(ctx, rev, entry.file)["module"]
    return {"file": entry.file, "modules": modules}


def _scene_entry(ctx, entry):
    target = Target(entry.id, entry.function, entry.old, entry.new)
    return {
        "id": entry.id,
        "command": _command_spec(ctx, entry),
        "bindings": _bindings(ctx, target),
    }


def _resource_binding(ctx, item):
    _name(item["name"])
    return {
        rev: {**_source(ctx, rev, item["file"]), "names": [item["name"]]}
        for rev in (ctx.old, ctx.new)
    }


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


def _request(request, entry):
    if not isinstance(request, dict) or request.keys() - {
        "method",
        "path",
        "query",
        "headers",
        "json",
        "body",
        "select",
    }:
        raise ValueError("Expected a local HTTP request")
    method, path = request.get("method"), request.get("path")
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or "#" in path
        or any(ord(c) < 32 for c in path)
        or not any(
            method == verb
            and re.fullmatch(
                "/".join(
                    "[^/]+" if part.startswith("{") and part.endswith("}") else re.escape(part)
                    for part in pattern.split("/")
                ),
                path.partition("?")[0],
            )
            for verb, pattern in entry.routes
        )
    ):
        raise ValueError("HTTP path or method is not a discovered route")
    if "body" in request and ("json" in request or not isinstance(request["body"], str)):
        raise ValueError("Expected one request body")
    headers = request.get("headers", {})
    if not isinstance(headers, dict) or not all(
        isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]+", k) for k, v in headers.items()
    ):
        raise ValueError("Invalid request headers")
    fields = request.get("select", [])
    if not isinstance(fields, list) or not all(
        isinstance(k, str) and re.fullmatch(r"(?:status|body|headers|exception)(?:\.[\w-]+)*", k)
        for k in fields
    ):
        raise ValueError("Invalid HTTP output selection")
    if not isinstance(request.get("query", {}), dict):
        raise ValueError("Expected query parameters")


def _entry(ctx, plan):
    choices = [
        e
        for e in ctx.entries
        if plan.target in e.targets
        and e.adapter == plan.adapter
        and (plan.entry is None or plan.entry == e.id)
    ]
    if len(choices) != 1:
        raise ValueError("Expected one related public entry from both revisions")
    return choices[0]


def render(probe: Probe, ctx: Context) -> str:
    """Only render the supplied input. The pipeline checks live calls with prepare()."""
    return _render(probe, ctx, preflight=False)[1]


def _import_files(config, revision):
    """Use the same resolved entries as the script, including indirect calls."""
    files = set()
    entries = list(config.get("entries", {}).values())
    if config["adapter"] != "scenario" or any(s["op"] == "call" for s in config["calls"]):
        entries.append(config)
    for entry in entries:
        if command := entry.get("command"):
            files.add(command["file"])
        elif binding := entry["bindings"][revision]:
            if "file" in binding:
                files.add(binding["file"])
    for choices in config.get("classes", {}).values():
        files.add(choices[revision]["file"])
    return files


def prepare(
    probe: Probe, ctx: Context, *, imports: dict[str, set[str]] | None = None
) -> tuple[Probe, str]:
    """Return the actual input and script after checking both revisions."""
    if command := entrypoints.option_entry(
        ctx, replace(probe.plan, args=probe.args, kwargs=probe.kwargs)
    ):
        probe = replace(
            probe, plan=replace(probe.plan, adapter="cli", entry=command.id, receiver=None)
        )
    return _render(probe, ctx, preflight=True, imports=imports)


def _render(probe, ctx, *, preflight, imports=None):
    plan = probe.plan
    target = next((t for t in ctx.targets if t.id == plan.target), None)
    if not target:
        raise ValueError(f"Unknown target: {plan.target}")
    if plan.adapter not in {"direct", "sequence", "cli", "http", "public", "scenario"}:
        raise ValueError("Unknown adapter")
    if plan.observe not in {"return", "stdout", "exception", "calls"}:
        raise ValueError("Unknown observation")
    values = {"args": probe.args, "kwargs": probe.kwargs}
    _validate_json([values, plan.receiver])
    _call(values)
    entry = None
    if plan.adapter in {"cli", "http", "public"}:
        entry = _entry(ctx, plan)
        if plan.receiver is not None and (plan.adapter != "public" or "attrs" in plan.receiver):
            raise ValueError("Public entries construct their own instances")
        if plan.adapter == "cli":
            if probe.kwargs or not all(
                isinstance(arg, str) and "\0" not in arg for arg in probe.args
            ):
                raise ValueError("Expected command arguments as a list of strings")
        elif plan.adapter == "http":
            if probe.kwargs or not 1 <= len(probe.args) <= 64:
                raise ValueError("Expected 1–64 HTTP requests")
            for request in probe.args:
                _request(request, entry)
        target = Target(entry.id, entry.function, entry.old, entry.new)
    elif plan.entry is not None:
        if plan.adapter not in {"scenario", "sequence"}:
            raise ValueError("Unexpected entry for direct call")
        entry = next(
            (e for e in ctx.entries if e.id == plan.entry and plan.target in e.targets), None
        )
        if entry is None or (plan.adapter == "sequence" and entry.adapter != "public"):
            raise ValueError("Unknown shared entry")
        if entry.adapter == "public":
            target = Target(entry.id, entry.function, entry.old, entry.new)
    extra = scenarios.options(ctx, replace(plan, args=probe.args, kwargs=probe.kwargs))
    if plan.adapter == "scenario":
        scene = scenarios.prepare(
            ctx, target, probe, _request, lambda entry: _scene_entry(ctx, entry)
        )
        scene["classes"] = {k: _resource_binding(ctx, v) for k, v in scene["classes"].items()}
        extra.update(scene)
        calls = probe.args
    elif plan.adapter == "sequence":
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
        _call(receiver)
    if plan.adapter not in {"scenario", "http"}:
        scenarios._input([receiver, calls], {})
    if preflight:
        checked = signatures.prepare(probe, ctx, target, extra)
        if checked.args != probe.args or checked.kwargs != probe.kwargs or checked.plan != plan:
            # Recheck the allowlist after moving arguments, including state references.
            return _render(checked, ctx, preflight=False, imports=imports)
        probe = checked
    config = {
        "bindings": _bindings(ctx, target),
        "calls": calls,
        "receiver": receiver,
        "observe": plan.observe,
        "check_output": bool(plan.check and plan.check.op == "no_error"),
        **extra,
        "adapter": plan.adapter,
        "command": _command_spec(ctx, entry),
    }
    if imports is not None:
        for revision in (ctx.old, ctx.new):
            imports[revision] = _import_files(config, revision)
    data = json.dumps(config, ensure_ascii=True, allow_nan=False)
    modules = ["_probe", "_external", "_scene"]
    if plan.adapter in {"http", "cli", "scenario"}:
        modules.append("_public")
    code = harness(modules)
    if extra.get("split") is not None:
        code = UPGRADE + code
    hooks = "_public, _Client, _command" if "_public" in modules else "None, None, None"
    return probe, (
        code
        + f"\nmain({data!r}, _install, _scene, _watch, _plain, _materialize, {hooks}, _resolve_refs)\n"
    )
