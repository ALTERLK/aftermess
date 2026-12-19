"""Offline replies installed at imported network, model and clock interfaces only."""

import builtins
import importlib
import importlib.machinery
import io
import json
import os
import subprocess
import sys
from functools import partial
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


def _reject_external(event, args, *, version=None):
    if event == "subprocess.Popen" and version and version(*args):
        return
    if event in ("socket.connect", "socket.bind"):
        address = args[1]
        caller = sys._getframe(1)
        if (
            isinstance(address, tuple)
            and address[0] in ("127.0.0.1", "::1")
            and caller.f_code.co_name in ("_fallback_socketpair", "socketpair")
            and caller.f_globals.get("__name__") in ("socket", "asyncio.windows_utils")
        ):
            return
    if event in (
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.sendto",
        "socket.sendmsg",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "os.system",
        "os.fork",
        "os.forkpty",
    ) or event.startswith(("subprocess.", "os.exec", "os.spawn", "os.startfile", "os.posix_spawn")):
        raise PermissionError("Blocked by local offline run: " + event)


def _offline(stack, local=None):
    """Pin read-only version queries to the host binary, even on Windows."""
    binary = os.environ.pop("AFTERMESS_GIT", "")
    log = os.environ.pop("AFTERMESS_VERSION_LOG", "")
    if not binary or not log:
        sys.addaudithook(partial(_reject_external, version=local))
        return

    # Never search the checkout, inherit a caller's loader options, or run a shell.
    folder = os.path.dirname(log)
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, HOME=folder)
    options = ("--version", "version")
    names = {os.path.normcase(binary), "git"}
    if os.name == "nt":
        names.add("git.exe")

    class VersionQuery(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            if (
                rest
                or kwargs.get("shell")
                or kwargs.get("preexec_fn")
                or not isinstance(args, (list, tuple))
                or len(args) != 2
                or args[1] not in options
                or os.path.normcase(os.fsdecode(args[0])) not in names
                or os.path.normcase(os.fsdecode(kwargs.get("executable") or binary)) not in names
            ):
                raise PermissionError("Blocked by local offline run: subprocess.Popen")
            kwargs.update(executable=binary, cwd=folder, env=env)
            super().__init__([binary, args[1]], **kwargs)

    def permitted(executable, argv, cwd, environ):
        if local is not None and local(executable, argv, cwd, environ):
            return True
        if executable != binary or cwd != folder or environ is not env:
            return False
        for flag in options:
            command = [binary, flag]
            # Windows uses a command line in its audit event.
            if argv == command or argv == subprocess.list2cmdline(command):
                with open(log, "a", encoding="ascii") as stream:
                    stream.write(flag + "\n")
                return True
        return False

    sys.addaudithook(partial(_reject_external, version=permitted))
    stack.enter_context(patch.object(subprocess, "Popen", VersionQuery))


def _throw(spec, module):
    name = spec["type"]
    text = spec.get("message", "offline error")
    cls = getattr(builtins, name, None)
    if cls is None:
        cls = getattr(module, name, None)
    if not isinstance(cls, type) or not issubclass(cls, Exception):
        raise ImportError(f"Unavailable external exception: {name}")
    status = spec.get("status")
    req = SimpleNamespace(method="POST", url="https://offline.invalid/")
    if not issubclass(cls, (OSError, ValueError, RuntimeError, TypeError, LookupError)) or status:
        res = SimpleNamespace(request=req, status_code=status or 500, headers={}, text=text)
        for kwargs in ({"response": res, "body": {"message": text}}, {"request": req}):
            try:
                err = cls(text, **kwargs)
            except TypeError:
                continue
            raise err
        if not status:
            try:
                err = cls(request=req)
            except TypeError:
                pass
            else:
                raise err
    raise cls(text)


class _Vectors(list):
    def tolist(self):
        return list(self)


class _Encoder:
    """A small deterministic external feature service, independent of the store."""

    def __init__(self, *args, **kwargs):
        pass

    def get_sentence_embedding_dimension(self):
        return 8

    get_embedding_dimension = get_sentence_embedding_dimension

    def encode(self, values, *args, **kwargs):
        import hashlib

        def vector(text):
            digest = hashlib.sha256(str(text).encode()).digest()
            return _Vectors((v + 1) / 256 for v in digest[:8])

        if isinstance(values, str):
            return vector(values)
        return _Vectors(vector(t) for t in values)


def _chat_reply(data):
    if not isinstance(data, dict):
        data = {"content": data}
    calls = []
    for i, call in enumerate(data.get("tools", [])):
        fn = SimpleNamespace(name=call["name"], arguments=json.dumps(call.get("arguments", {})))
        calls.append(SimpleNamespace(id=f"call-{i}", type="function", function=fn))
    message = SimpleNamespace(content=data.get("content"), tool_calls=calls or None)
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")
    usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    return SimpleNamespace(choices=[choice], usage=usage)


def _stream(step, module):
    for text in step.get("chunks", []):
        delta = SimpleNamespace(content=text)
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None
        )
    if "raise" in step:
        _throw(step["raise"], module)
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _respond(kind, module, steps, calls, ident):
    iterator = iter(steps)

    def reply(*args, **kwargs):
        step = next(iterator, None)
        calls.append({"service": ident, "args": args, "kwargs": kwargs})
        if step is None:
            if steps:
                raise RuntimeError("Offline response queue exhausted")
            step = {"return": "offline"}
        if kind == "chat" and kwargs.get("stream") and "chunks" in step:
            return _stream(step, module)
        if "raise" in step:
            _throw(step["raise"], module)
        value = step.get("return")
        if kind == "chat":
            if kwargs.get("stream"):
                text = value.get("content", "") if isinstance(value, dict) else str(value)
                return _stream({"chunks": [text]}, module)
            return _chat_reply(value)
        if kind == "network":
            text = value if isinstance(value, str) else json.dumps(value)
            obj = io.BytesIO(text.encode())
            obj.text = text
            obj.content = text.encode()
            obj.status = obj.status_code = step.get("status", 200)
            obj.json = lambda: value
            obj.headers = step.get("headers", {})
            return obj
        return value

    if kind == "chat":

        async def chunks(it):
            for item in it:
                yield item

        async def async_reply(*args, **kwargs):
            result = reply(*args, **kwargs)
            return chunks(result) if kwargs.get("stream") else result

        send = async_reply if ident.rpartition(".")[2].startswith("Async") else reply
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=send)))
        return lambda *a, **kw: client
    return reply


class _OnImport:
    """Wrap only an imported service module, leaving unrelated probes lightweight."""

    def __init__(self, module, apply):
        self.module = module
        self.patches = [apply]

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.module:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if not spec or not spec.loader:
            return None
        self.loader = spec.loader
        spec.loader = self
        return spec

    def create_module(self, spec):
        return self.loader.create_module(spec)

    def exec_module(self, lib):
        self.loader.exec_module(lib)
        for apply in self.patches:
            apply(lib)


def _project_clock(real, fake):
    # The event loop and libraries have independent clocks and must not drain the queue.
    root = os.path.normcase(os.path.abspath(os.environ["PYTHONPATH"])) + os.sep

    def clock(*args, **kwargs):
        filename = os.path.normcase(sys._getframe(1).f_code.co_filename)
        if filename.startswith(root):
            return fake(*args, **kwargs)
        return real(*args, **kwargs)

    return clock


def _install(config, stack, calls):
    """A script cannot ask the harness to replace a local implementation."""
    _offline(stack)
    services = config["services"]
    for callback in config["callbacks"]:
        key = callback["id"]
        _, param, action = key.rsplit(".", 2)
        for i in callback["locations"]:
            step = config["receiver"] if i is None else config["calls"][i]
            registry = step.setdefault("kwargs", {}).setdefault(param, {})
            if not isinstance(registry, dict) or action in registry:
                raise ValueError("Conflicting external callback")
            registry[action] = _respond("callback", builtins, services[key]["steps"], calls, key)
    hooks = {}
    for ident, config in services.items():
        if config["kind"] == "callback":
            continue
        module, _, attribute = ident.rpartition(".")
        kind = config["kind"]
        if kind == "vectors" and module not in sys.modules:
            lightweight = ModuleType(module)
            setattr(lightweight, attribute, _Encoder)
            sys.modules[module] = lightweight
            stack.callback(sys.modules.pop, module, None)
            continue

        def apply(lib, kind=kind, config=config, attribute=attribute, ident=ident):
            fake = (
                _Encoder
                if kind == "vectors"
                else _respond(kind, lib, config["steps"], calls, ident)
            )
            if hasattr(lib, attribute):
                if kind == "clock":
                    fake = _project_clock(getattr(lib, attribute), fake)
                stack.enter_context(patch.object(lib, attribute, fake))

        if kind == "chat" and module not in sys.modules:
            if module in hooks:
                hooks[module].patches.append(apply)
            else:
                hook = hooks[module] = _OnImport(module, apply)
                sys.meta_path.insert(0, hook)
                stack.callback(sys.meta_path.remove, hook)
        else:
            apply(importlib.import_module(module))
