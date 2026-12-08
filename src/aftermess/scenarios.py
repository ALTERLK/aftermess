"""Validate stateful input data against a catalog built from both revisions."""

import re
from dataclasses import replace
from pathlib import PureWindowsPath

from . import environment
from .schema import Probe, _validate_json

_TYPES = {"call", "method", "new", "read", "mkdir", "write", "delete", "http", "cli", "upgrade"}
_COMMON = {"op", "save", "record", "repeat"}
_ACTION_FIELDS = {
    "call": {"args", "kwargs", "on"},
    "method": {"args", "kwargs", "on", "method"},
    "new": {"args", "kwargs", "class"},
    "read": {"path"},
    "mkdir": {"path"},
    "write": {"path", "text"},
    "delete": {"path"},
    "http": {"request", "entry"},
    "cli": {"args", "entry"},
    "upgrade": set(),
}


def _path(path, *, root=False):
    if not isinstance(path, str) or not path or any(c in path for c in ":\0"):
        raise ValueError("Invalid scratch path")
    parts = PureWindowsPath(path)
    if (
        parts.anchor
        or not root
        and not parts.parts
        or parts.is_reserved()
        or any(p.casefold() in ("..", ".git") or p.endswith((" ", ".")) for p in parts.parts)
    ):
        raise ValueError("Expected a relative scratch path")


def _name(key):
    if not isinstance(key, str) or not key.isidentifier() or key.startswith("_"):
        raise ValueError("Expected a plain name")
    return key


def _input(value, refs):
    if isinstance(value, list):
        for item in value:
            _input(item, refs)
    elif isinstance(value, dict):
        if set(value) in ({"$path"}, {"$strpath"}):
            _path(next(iter(value.values())), root=True)
        elif set(value) == {"$ref"}:
            if _name(value["$ref"]) not in refs:
                raise ValueError("Unknown state reference")
        else:
            for k, v in value.items():
                if k.startswith("$"):
                    raise ValueError("Only state references and confined paths are allowed")
                _input(v, refs)


def _validate_reply(step):
    if not isinstance(step, dict) or step.keys() - {
        "return",
        "raise",
        "chunks",
        "status",
        "headers",
        "repeat",
    }:
        raise ValueError("Invalid external response")
    if "return" in step:
        if "raise" in step or "chunks" in step:
            raise ValueError("Choose a reply or a failure")
    elif not ("raise" in step or "chunks" in step):
        raise ValueError("Missing response")
    if "chunks" in step and (
        not isinstance(step["chunks"], list) or not all(isinstance(v, str) for v in step["chunks"])
    ):
        raise ValueError("Expected a list of text chunks")
    if "raise" in step:
        failure = step["raise"]
        if not isinstance(failure, dict) or failure.keys() - {"type", "message", "status"}:
            raise ValueError("Invalid external error")
        name = _name(failure.get("type"))
        if not name.endswith(("Error", "Exception", "Timeout")):
            raise ValueError("Expected an external exception type")
        if not isinstance(failure.get("message", ""), str):
            raise ValueError("Expected an error message")
    for obj in (step, step.get("raise", {})):
        if "status" in obj and (type(obj["status"]) is not int or not 100 <= obj["status"] <= 599):
            raise ValueError("Expected a numeric response status")
    if not isinstance(step.get("headers", {}), dict):
        raise ValueError("Expected response headers")
    n = step.get("repeat", 1)
    if type(n) is not int or not 1 <= n <= 64:
        raise ValueError("Invalid external response repetition")
    return n


def options(ctx, plan):
    _validate_json([plan.env, plan.stubs, plan.watch])
    for key, val in plan.env.items():
        if (
            not environment.allowed(key)
            or key not in ctx.variables
            or not isinstance(val, str)
            or "\0" in val
        ):
            raise ValueError("Unknown environment setting")
        if environment.credential(key) and val not in ("", environment.PLACEHOLDER):
            raise ValueError("Credentials must use an offline placeholder")
    services = {}
    allowed = {s.id: s.kind for s in ctx.services}
    callbacks = []
    for key in sorted(plan.stubs.keys() - allowed.keys()):
        parts = key.rsplit(".", 2)
        owner = next(
            (
                r
                for r in ctx.resources
                if len(parts) == 3 and r.id == parts[0] and parts[1] in r.external_mappings
            ),
            None,
        )
        if not owner or not re.fullmatch(r"[a-zA-Z0-9][\w-]{0,95}", parts[2]):
            raise ValueError("Only a discovered external service can be replaced")
        locations = []
        if plan.adapter == "scenario":
            locations = [
                i
                for i, s in enumerate(plan.args)
                if isinstance(s, dict) and s.get("op") == "new" and s.get("class") == owner.id
            ]
        elif plan.adapter in ("direct", "sequence") and not plan.entry:
            t = next((t for t in ctx.targets if t.id == plan.target), None)
            if (
                t
                and t.new
                and t.old
                and t.new.file == t.old.file == owner.file
                and t.function.rpartition(".")[0] == owner.name
                and not t.function.endswith(".__init__")
            ):
                locations = [None]
        if not locations:
            raise ValueError("External callbacks require a matching real receiver")
        callbacks.append({"id": key, "locations": locations})
        allowed[key] = "callback"
    for key, kind in allowed.items():
        if key not in plan.stubs and kind not in ("vectors", "chat"):
            continue
        rows = plan.stubs.get(key, [])
        if not isinstance(rows, list) or len(rows) > 64 or (kind == "vectors" and rows):
            raise ValueError("Invalid service response queue")
        steps = [r for r in rows for _ in range(_validate_reply(r))]
        if len(steps) > 128:
            raise ValueError("External response queue is too long")
        services[key] = {"kind": kind, "steps": steps}
    watch = plan.watch
    if watch is not None:
        if set(watch) != {"class", "method", "parameters"}:
            raise ValueError("Expected a method observation")
        item = next((t for t in ctx.resources if t.id == watch["class"]), None)
        method = _name(watch["method"])
        names = watch["parameters"]
        if not item or method not in item.methods or not isinstance(names, list) or not names:
            raise ValueError("Unknown observed method")
        for name in names:
            if name in ("self", "cls") or not re.search(
                r"\b" + _name(name) + r"\b", item.methods[method]
            ):
                raise ValueError("Unknown observed parameter")
        watch = {**watch, "class": item.name, "file": item.file}
    return {"env": plan.env, "services": services, "watch": watch, "callbacks": callbacks}


def prepare(ctx, target, probe, request, binding):
    plan = probe.plan
    if plan.receiver is not None or probe.kwargs or not 2 <= len(probe.args) <= 64:
        raise ValueError("A scenario needs 2–64 steps and no outer receiver or kwargs")
    refs = {}
    classes = {}
    entries = {}
    budget = 0
    count = 0
    split = None
    active = False
    for i, step in enumerate(probe.args):
        if not isinstance(step, dict):
            raise ValueError("Expected a scenario step")
        op = step.get("op")
        if (
            not isinstance(op, str)
            or op not in _TYPES
            or step.keys() - _COMMON - _ACTION_FIELDS[op]
        ):
            raise ValueError("Invalid scenario action")
        repeat = step.get("repeat", 1)
        if (
            type(repeat) is not int
            or not 1 <= repeat <= 64
            or not isinstance(step.get("record", True), bool)
        ):
            raise ValueError("Invalid scenario repetition or observation")
        args, kwargs = step.get("args", []), step.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("Expected call arguments")
        _input([args, kwargs], refs)
        if op in {"call", "new", "method", "http", "cli"}:
            count += repeat
        if op == "upgrade":
            if split is not None or set(step) != {"op"} or not i or i == len(probe.args) - 1:
                raise ValueError("An upgrade needs one writer and one reader")
            refs.clear()
            split = i
            active = False
            continue
        resource = None
        if op in ("write", "read", "mkdir", "delete"):
            _path(step.get("path"))
            if op == "write":
                if not isinstance(step.get("text"), str):
                    raise ValueError("Missing file contents")
                budget += len(step["text"].encode()) * repeat
            elif repeat != 1:
                raise ValueError("Only writes can repeat file contents")
        elif op == "new":
            resource = next((v for v in ctx.resources if v.id == step.get("class")), None)
            if not resource or "save" not in step:
                raise ValueError("Unknown project constructor or missing state name")
            classes[resource.id] = {"file": resource.file, "name": resource.name}
        elif op == "method":
            owner = refs.get(_name(step.get("on")))
            if owner is None or _name(step.get("method")) not in owner.methods:
                raise ValueError("Unknown project method")
            if (
                owner.file == (target.new or target.old).file
                and target.function == f"{owner.name}.{step['method']}"
            ):
                active = True
        elif op == "call":
            active = True
            if "on" in step:
                owner = refs.get(_name(step["on"]))
                if (
                    owner is None
                    or owner.name != target.function.rpartition(".")[0]
                    or owner.file != (target.new or target.old).file
                ):
                    raise ValueError("Wrong target receiver")
        elif op in {"cli", "http"}:
            active = True
            key = step.get("entry", plan.entry)
            choices = [
                e
                for e in ctx.entries
                if plan.target in e.targets and e.adapter == op and (not key or key == e.id)
            ]
            if len(choices) != 1:
                raise ValueError("Unknown scenario entry")
            e = choices[0]
            if op == "http":
                request(step.get("request"), e)
                for field in ("json", "query"):
                    _input(step["request"].get(field), refs)
            elif not all(
                (isinstance(a, str) and "\0" not in a)
                or (isinstance(a, dict) and set(a) == {"$strpath"})
                for a in args
            ):
                raise ValueError("Expected string command arguments")
            entries[str(i)] = binding(e)
        if "save" in step:
            if op in ("write", "delete", "mkdir"):
                raise ValueError("This step has no result")
            refs[_name(step["save"])] = resource
    if count > 96 or budget > 1048576 or not active:
        raise ValueError("Invalid scenario size or no target operation")
    return {"classes": classes, "entries": entries, "split": split}


def shared_argument(ctx, plan):
    """A free function can receive a saved object as an argument, never as self."""
    if plan.adapter != "scenario" or plan.entry:
        return plan
    target = next((t for t in ctx.targets if t.id == plan.target), None)
    if not target or "." in target.function or not target.old or not target.new:
        return plan
    steps = list(plan.args)
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("op") != "call" or "on" not in step:
            continue
        args = step.get("args", [])
        kwargs = step.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            continue
        # A redundant qualifier is unambiguous only when the exact same reference
        # is forwarded explicitly. prepare() still validates its lifetime and type.
        if {"$ref": step["on"]} in (*args, *kwargs.values()):
            steps[i] = {k: v for k, v in step.items() if k != "on"}
    return replace(plan, args=steps)


def _folder_example(plan):
    """Find one complete setup and call that uses a file below a scratch directory."""
    if (
        plan.adapter != "scenario"
        or plan.entry
        or plan.stubs
        or plan.watch
        or plan.receiver is not None
        or plan.kwargs
        or plan.observe != "return"
        or not all(isinstance(s, dict) for s in plan.args)
    ):
        return
    steps = plan.args
    i = next((i for i, s in enumerate(steps) if s.get("op") == "call"), None)
    if not i or any(s.get("op") not in ("new", "method", "mkdir", "write") for s in steps[:i]):
        return
    setup, call = steps[:i], steps[i]
    if call.get("repeat", 1) != 1 or not call.get("record", True):
        return
    files = [s for s in setup if s["op"] == "write"]
    if len(files) != 1 or not files[0].get("text"):
        return
    file = PureWindowsPath(files[0]["path"])
    args = [*call.get("args", []), *call.get("kwargs", {}).values()]
    if not any(
        isinstance(v, dict)
        and len(v) == 1
        and ("$path" in v or "$strpath" in v)
        and PureWindowsPath(next(iter(v.values()))) in file.parents
        for v in args
    ):
        return
    # Only reopen stores whose data path was explicitly supplied, never a default location.
    stores = {
        s["save"]
        for s in setup
        if s["op"] == "new"
        and any(
            isinstance(v, dict) and ("$path" in v or "$strpath" in v)
            for v in (*s.get("args", []), *s.get("kwargs", {}).values())
        )
    }
    if not stores or not any({"$ref": name} in args or call.get("on") == name for name in stores):
        return
    observe = []
    for s in steps[i + 1 :]:
        if (
            s.get("op") != "method"
            or s.get("on") not in stores
            or s.get("args")
            or s.get("kwargs")
            or s.get("repeat", 1) != 1
            or "save" in s
        ):
            break
        # A companion probe records the result of the existing follow-up operation.
        observe.append({**s, "record": True})
    return setup, call, files[0], observe


def file_variants(ctx, plans):
    """Reuse real file setups and observed options for repeat, edit, removal and reopen checks."""
    choices = {}
    targets = {t.id: t for t in ctx.targets if t.old and t.new}
    for p in plans:
        if p.adapter != "scenario" or p.entry or p.target not in targets:
            continue
        try:
            if any(
                not isinstance(s, dict) or s.get("op") in ("cli", "http", "upgrade") for s in p.args
            ):
                continue
            prepare(ctx, targets[p.target], Probe(p, p.args, p.kwargs), None, None)
        except ValueError:
            continue
        if data := _folder_example(p):
            choices.setdefault(p.target, []).append((p, *data))
    for examples in choices.values():
        # Prefer an explicit observation of persistent state and a simple initial call.
        p, setup, call, file, observe = min(
            examples, key=lambda e: (not e[4], len(e[2].get("kwargs", {})))
        )
        base = replace(p, claim_id=None, mutations=(), check=None, decision="")
        read = [call, *observe]
        start = [*setup, *read]
        yield replace(base, args=[*start, *read], origin="state:repeat")
        for other, _, step, _, _ in examples:
            kw = step.get("kwargs", {})
            if (
                other.env == p.env
                and kw != call.get("kwargs", {})
                and len(step.get("args", [])) == len(call.get("args", []))
                and all(type(v) in (bool, int, float, str) for v in kw.values())
            ):
                yield replace(
                    base, args=[*start, {**call, "kwargs": kw}, *observe], origin="state:options"
                )
                break
        path = PureWindowsPath(file["path"])
        sibling = path.with_name("second-" + path.name).as_posix()
        yield replace(
            base,
            args=[
                *setup,
                {**file, "path": sibling},
                *read,
                {"op": "delete", "path": sibling},
                *read,
            ],
            origin="state:delete",
        )
        reopen = [s for s in setup if s["op"] in ("new", "method")]
        yield replace(
            base, args=[*start, {"op": "upgrade"}, *reopen, *read], origin="state:upgrade"
        )
