"""Fixed harness copied into trusted probe files. Requires only the standard library."""

import asyncio
import importlib
import importlib.util
import inspect
import json
import os
from collections.abc import Iterator
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from tempfile import TemporaryFile
from types import SimpleNamespace


def _value(item, calls):
    if isinstance(item, list):
        return [_value(x, calls) for x in item]
    if not isinstance(item, dict):
        return item
    if "$return" in item:
        result = _value(item["$return"], calls)

        def stub(*args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return result

        return stub
    if "$object" in item:
        return SimpleNamespace(**_value(item["$object"], calls))
    return {k: _value(v, calls) for k, v in item.items()}


def _load(binding, receiver):
    if binding is None:
        raise ImportError("Target unavailable in this revision")
    if binding.get("local"):
        raise ImportError("Nested local functions cannot be imported directly")
    root = Path(os.environ["PYTHONPATH"]).resolve()
    expected = (root / binding["file"]).resolve()
    name = binding["module"]
    spec = importlib.util.find_spec(name)
    if (
        not expected.is_relative_to(root)
        or not spec
        or not spec.origin
        or Path(spec.origin).resolve() != expected
    ):
        raise ImportError(f"Expected {name} in the selected revision")
    module = importlib.import_module(name)
    if Path(module.__file__).resolve() != expected:
        raise ImportError("Module origin changed during import")
    *owners, leaf = binding["names"]
    if not owners:
        return vars(module)[leaf]
    cls = module
    for part in owners:
        cls = vars(cls).get(part)
        if not inspect.isclass(cls):
            raise ImportError("Nested local functions cannot be imported directly")
    if leaf == "__init__":
        return cls
    attr = vars(cls)[leaf]
    if isinstance(attr, (classmethod, staticmethod)):
        return getattr(cls, leaf)
    if "attrs" in receiver:
        obj = object.__new__(cls)
        vars(obj).update(receiver["attrs"])
    else:
        obj = cls(*receiver.get("args", []), **receiver.get("kwargs", {}))
    if leaf == "__call__":
        return obj
    if isinstance(attr, property):
        return lambda: getattr(obj, leaf)
    return getattr(obj, leaf)


def main(data, dispatch=None):
    config = json.loads(data)
    binding = config["bindings"][os.environ["AFTERMESS_REVISION"]]
    calls = []
    steps, receiver = config["calls"], config["receiver"] or {}
    if config["mock"]:
        steps, receiver = _value([steps, receiver], calls)
    observe = config["observe"]
    with ExitStack() as stack:
        loop = stack.enter_context(asyncio.Runner())
        if observe != "stdout" or dispatch:
            stream = stack.enter_context(TemporaryFile("w+", encoding="utf-8"))
            stack.enter_context(redirect_stdout(stream))
        if dispatch:
            result = dispatch(config, binding, loop, stack, _load)
        else:
            target = _load(binding, receiver)
            for step in steps:
                invoke = getattr(target.__self__, step["method"]) if "method" in step else target
                for _ in range(step.get("repeat", 1)):
                    result = invoke(*step.get("args", []), **step.get("kwargs", {}))
                    if inspect.iscoroutine(result):
                        result = loop.run(result)
                    if isinstance(result, Iterator):
                        result = list(result)
    if observe == "stdout" and not dispatch:
        return
    if observe == "exception":
        result = None
    if observe == "calls":
        result = calls
    print(json.dumps(result, ensure_ascii=False, default=repr))
