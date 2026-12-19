"""Execute validated scenes using real constructors inside a temporary checkout."""

import dataclasses
import inspect
import json
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path


def _state_path(name):
    base = Path(os.environ["AFTERMESS_STATE"]).resolve()
    path = base / name
    if not path.resolve().is_relative_to(base) or path.is_symlink():
        raise ValueError("Path outside scenario state")
    return path


def _resolve_refs(value, refs):
    if isinstance(value, list):
        return [_resolve_refs(v, refs) for v in value]
    if isinstance(value, dict):
        if "$path" in value:
            return _state_path(value["$path"])
        if "$strpath" in value:
            return str(_state_path(value["$strpath"]))
        if "$ref" in value:
            return refs[value["$ref"]]
        return {k: _resolve_refs(v, refs) for k, v in value.items()}
    return value


def _materialize(value, loop):
    if inspect.isawaitable(value):
        value = loop.run(value)
    if inspect.isasyncgen(value):

        async def collect(items):
            return [v async for v in items]

        value = loop.run(collect(value))
    if isinstance(value, Iterator):
        return list(value)
    return value


def _plain(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if callable(getattr(value, "model_dump", None)):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        root = Path(os.environ["AFTERMESS_STATE"])
        if value.is_relative_to(root):
            return value.relative_to(root).as_posix()
    return repr(value)


def _watch(spec, stack):
    """Trace arguments on entry without replacing the method or its receiver."""
    seen = []
    module = (Path(os.environ["PYTHONPATH"]) / spec["file"]).resolve()
    qual = spec["class"] + "." + spec["method"]
    original = sys.getprofile()

    def matches(frame):
        code = frame.f_code
        if hasattr(code, "co_qualname"):
            return code.co_qualname == qual
        if code.co_name != spec["method"]:
            return False
        owner = frame.f_globals.get(spec["class"])
        if not isinstance(owner, type):
            return False
        method = vars(owner).get(spec["method"])
        if isinstance(method, (staticmethod, classmethod)):
            method = method.__func__
        return getattr(method, "__code__", None) is code

    def trace(frame, event, arg):
        if (
            event == "call"
            and matches(frame)
            and Path(frame.f_code.co_filename).resolve() == module
        ):
            values = {key: frame.f_locals.get(key) for key in spec["parameters"]}
            seen.append(json.loads(json.dumps(values, default=_plain, ensure_ascii=False)))

    stack.callback(sys.setprofile, original)
    previous = threading.getprofile() if hasattr(threading, "getprofile") else None
    stack.callback(threading.setprofile, previous)
    threading.setprofile(trace)
    sys.setprofile(trace)
    return seen


def _scene(config, binding, loop, stack, load, client, command):
    phase = os.environ["AFTERMESS_PHASE"]
    steps = config["calls"]
    start = 0
    end = len(steps)
    if config["split"] is not None:
        if phase == "write":
            end = config["split"]
        elif phase == "read":
            start = config["split"] + 1
        else:
            raise RuntimeError("Missing upgrade phase")
    refs = {}
    outputs = []
    clients = {}
    target = None
    for index in range(start, end):
        step = steps[index]
        op = step["op"]
        times = step.get("repeat", 1)
        if op in ("write", "mkdir", "read", "delete"):
            path = _state_path(step["path"])
            if op == "mkdir":
                path.mkdir(exist_ok=True, parents=True)
                continue
            if op == "write":
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes((step["text"] * times).encode())
                continue
            if op == "delete":
                path.unlink()
                continue
        args = _resolve_refs(step.get("args", []), refs)
        kwargs = _resolve_refs(step.get("kwargs", {}), refs)
        for _ in range(times):
            if op == "read":
                result = path.read_bytes().decode()
            elif op == "new":
                info = config["classes"][step["class"]][os.environ["AFTERMESS_REVISION"]]
                result = load(info, {})(*args, **kwargs)
            elif op == "method":
                attr = getattr(refs[step["on"]], step["method"])
                result = attr(*args, **kwargs) if callable(attr) else attr
            elif op == "call":
                if not binding:
                    raise ImportError("Target unavailable in this revision")
                if "on" in step:
                    result = getattr(refs[step["on"]], binding["names"][-1])(*args, **kwargs)
                else:
                    if target is None:
                        target = load(binding, {})
                    result = target(*args, **kwargs)
            elif op == "cli":
                result = command(config["entries"][str(index)]["command"], args)
            elif op == "http":
                entry = config["entries"][str(index)]
                if entry["id"] not in clients:
                    spec = entry["bindings"][os.environ["AFTERMESS_REVISION"]]
                    app = _materialize(load(spec, {})(), loop)
                    clients[entry["id"]] = client(app, loop, stack)
                req = step["request"].copy()
                for field in ("json", "query"):
                    if field in req:
                        req[field] = _resolve_refs(req[field], refs)
                result = clients[entry["id"]].send(req)
            else:
                raise ValueError("Unknown step")
            result = _materialize(result, loop)
            if "save" in step:
                refs[step["save"]] = result
            if step.get("record", op != "new"):
                # Preserve earlier values even if the receiver later mutates them.
                outputs.append(json.loads(json.dumps(result, default=_plain, ensure_ascii=False)))
    return outputs
