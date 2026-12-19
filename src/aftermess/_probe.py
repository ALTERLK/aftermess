"""Fixed harness copied into trusted probe files. Requires only the standard library."""

import asyncio
import importlib
import importlib.util
import inspect
import json
import os
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryFile
from types import SimpleNamespace


def _import_target(name, file):
    root = Path(os.environ["PYTHONPATH"]).resolve()
    expected = (root / file).resolve()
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
    return module


def _check_import(name, file, offline):
    root = Path(os.environ["PYTHONPATH"]).resolve()
    with ExitStack() as stack:
        stream = stack.enter_context(TemporaryFile("w+", encoding="utf-8"))
        stack.enter_context(redirect_stdout(stream))
        offline(stack)
        module = _import_target(name, file)
        origin = Path(module.__file__).resolve().relative_to(root)
    print(json.dumps([module.__name__, origin.as_posix()]))


def _load(binding, receiver):
    if binding is None:
        raise ImportError("Target unavailable in this revision")
    if binding.get("local"):
        raise ImportError("Nested local functions cannot be imported directly")
    module = _import_target(binding["module"], binding["file"])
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
    obj = cls(*receiver.get("args", []), **receiver.get("kwargs", {}))
    if leaf == "__call__":
        return obj
    if isinstance(attr, property):
        return lambda: getattr(obj, leaf)
    return getattr(obj, leaf)


@contextmanager
def _event_loop():
    """Keep a single loop across calls and cleanup, including on 3.9 and 3.10."""
    if hasattr(asyncio, "Runner"):
        with asyncio.Runner() as runner:
            yield runner
        return
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield SimpleNamespace(run=loop.run_until_complete)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def main(data, install, scene, watch, plain, materialize, dispatch, client, command, resolve):
    config = json.loads(data)
    binding = config["bindings"][os.environ["AFTERMESS_REVISION"]]
    calls = []
    config["receiver"] = config["receiver"] or {}
    steps, receiver = config["calls"], config["receiver"]
    observe = config["observe"]
    adapter = config["adapter"]
    capture = observe != "stdout" or adapter in ("http", "cli") or config["watch"]
    with ExitStack() as stack:
        os.environ.update(config["env"])
        loop = stack.enter_context(_event_loop())
        if capture:
            stream = stack.enter_context(TemporaryFile("w+", encoding="utf-8"))
            stack.enter_context(redirect_stdout(stream))
        install(config, stack, calls)
        # Import application dependencies before profiling request handling.
        if config["watch"] and adapter == "http":
            _load(binding, {})
        watched = watch(config["watch"], stack) if config["watch"] else None
        if adapter == "scenario":
            result = scene(config, binding, loop, stack, _load, client, command)
        elif adapter in ("cli", "http"):
            result = dispatch(config, binding, loop, stack, _load)
        else:
            target = _load(binding, resolve(receiver, {}))
            for step in resolve(steps, {}):
                invoke = getattr(target.__self__, step["method"]) if "method" in step else target
                for _ in range(step.get("repeat", 1)):
                    result = materialize(
                        invoke(*step.get("args", []), **step.get("kwargs", {})), loop
                    )
        if config.get("check_output") and os.environ.get("AFTERMESS_CAPTURE"):
            # The return value still owns stdout. Save printed diagnostics separately.
            text = ""
            if capture:
                stream.seek(0)
                text = stream.read()
            Path(os.environ["AFTERMESS_CAPTURE"]).write_text(text, encoding="utf-8")
    if not capture:
        return
    if watched is not None:
        result = watched
    elif observe == "exception":
        result = None
    elif observe == "calls":
        result = calls
    print(json.dumps(result, ensure_ascii=False, default=plain))
