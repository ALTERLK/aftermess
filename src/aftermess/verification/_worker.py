"""Injected observer. Keep compatible with target interpreters from 3.9 onwards."""

import importlib
import json
import os
import re
import runpy
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager, redirect_stderr
from functools import cache
from pathlib import Path


def has_block_message(value):
    """Inspect plain results without calling user-defined repr or iterators."""
    marker = "Blocked by local offline run:"
    pending, seen = [value], set()
    while pending:
        item = pending.pop()
        if type(item) is str and marker in item:
            return True
        if type(item) is bytes and marker.encode() in item:
            return True
        if type(item) in (dict, tuple, list, set, frozenset) and id(item) not in seen:
            seen.add(id(item))
            pending.extend(item)
            if type(item) is dict:
                pending.extend(item.values())
    return False


def restrict_writes(root, channel):
    """Catch accidental writes outside the checkout and the run's private directories."""
    temporary = Path(tempfile.gettempdir()).resolve()
    null = Path(os.devnull).resolve()
    writes = {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.truncate", "os.utime"}

    def audit(event, args):
        if event == "open":
            if not args[2] & (os.O_RDWR | os.O_WRONLY | os.O_CREAT | os.O_TRUNC):
                return
            paths = args[:1]
        elif event in writes:
            paths = args[:1]
        elif event in ("os.rename", "os.link"):
            paths = args[:2]
        elif event == "os.symlink":
            paths = args[1:2]
        else:
            return
        for raw in paths:
            if isinstance(raw, int):
                continue
            file = Path(os.fsdecode(raw)).resolve()
            if file != null and not any(file.is_relative_to(p) for p in (root, temporary, channel)):
                error = PermissionError(f"Write outside temporary checkout: {file}")
                error.outside_checkout = True
                raise error

    sys.addaudithook(audit)


def missing_binding(error):
    """Use the actual import or attribute exception, never text printed by a test."""
    if isinstance(error, ModuleNotFoundError) and error.name:
        return {"module": error.name}
    if isinstance(error, ImportError) and error.name:
        match = re.match(r"cannot import name ['\"]([^'\"]+)['\"] from ", str(error))
        if match:
            return {"symbol": error.name + "." + match[1]}
    if isinstance(error, AttributeError):
        obj, name = getattr(error, "obj", None), getattr(error, "name", None)
        if obj is not None and name:
            if isinstance(obj, type(sys)):
                return {"symbol": obj.__name__ + "." + name}
            cls = obj if isinstance(obj, type) else type(obj)
            return {"symbol": f"{cls.__module__}.{cls.__qualname__}.{name}"}
        # Older interpreters do not provide AttributeError.obj or AttributeError.name.
        match = re.fullmatch(r"module '([^']+)' has no attribute '([^']+)'", str(error))
        if match:
            return {"symbol": ".".join(match.groups())}
        match = re.fullmatch(
            r"(?:type object )?'([^']+)'(?: object)? has no attribute '([^']+)'", str(error)
        )
        if match:
            return {"member": ".".join(match.groups())}
    return {}


class Observer:
    def __init__(self, root, spec):
        self.root = root
        self.spec = spec
        self.modules = spec["modules"]
        self.targets = spec["targets"]
        self.location = cache(self._location)
        self.lines = {file: set() for file in self.targets}
        self.entered = {file: set() for file in self.targets}
        self.data = {"items": [], "phases": [], "imports": {}, "errors": []}

    def _location(self, filename):
        if not filename or filename.startswith("<"):
            return None
        path = Path(filename).resolve()
        if path.is_relative_to(self.root):
            return path.relative_to(self.root).as_posix()
        return None

    def origin(self, name, path):
        if not path:
            return
        file = self.location(os.fsdecode(path))
        if file not in self.targets and name not in self.targets.values():
            return
        actual = str(Path(path).resolve())
        if name in self.targets.values() and file not in self.targets:
            message = f"Module outside selected revision: {name} ({actual})"
            if message not in self.data["errors"]:
                self.data["errors"].append(message)
        self.data["imports"][name] = actual
        if file in self.targets:
            self.data.setdefault("import_files", {})[name] = file

    def trace(self, frame, event, arg):
        if event != "call":
            return
        if frame.f_code.co_name == "error" and frame.f_globals.get("__name__") == "argparse":
            message = frame.f_locals.get("message")
            if type(message) is str and message.startswith("unrecognized arguments: "):
                for token in message.split()[2:]:
                    if token.startswith("-"):
                        self.data.setdefault("rejected_options", []).append(token.split("=", 1)[0])
        if (
            frame.f_code.co_name == "__init__"
            and frame.f_globals.get("__name__") == "click.exceptions"
        ):
            option = frame.f_locals.get("option_name")
            if type(option) is str and type(frame.f_locals.get("self")).__name__ == "NoSuchOption":
                self.data.setdefault("rejected_options", []).append(option)
        file = self.location(frame.f_code.co_filename)
        if file not in self.lines:
            return
        if frame.f_code.co_name == "<module>":
            self.origin(frame.f_globals.get("__name__", ""), frame.f_globals.get("__file__"))
        else:
            self.entered[file].add(frame.f_code.co_firstlineno)
        lines = self.lines[file]

        def observe(frame, event, arg):
            if event == "line":
                lines.add(frame.f_lineno)
            elif event == "return" and has_block_message(arg):
                self.data["offline_blocked"] = True
            elif event == "exception" and has_block_message(BaseException.args.__get__(arg[1])):
                self.data["offline_blocked"] = True
            return observe

        return observe

    @contextmanager
    def measure(self):
        sys.settrace(self.trace)
        threading.settrace(self.trace)
        try:
            yield
        finally:
            threading.settrace(None)
            sys.settrace(None)
            for name, module in list(sys.modules.items()):
                if name in self.targets.values():
                    self.origin(name, getattr(module, "__file__", None))
            self.data["lines"] = {k: sorted(v) for k, v in self.lines.items()}
            self.data["entered"] = {k: sorted(v) for k, v in self.entered.items() if v}

    def pytest_collection_finish(self, session):
        self.data["items"] = [item.nodeid for item in session.items]
        self.data["config"] = str(session.config.inipath or "")

    def pytest_collectreport(self, report):
        if has_block_message((report.capstdout, report.capstderr)):
            self.data["offline_blocked"] = True
        if report.failed:
            self.data["errors"].append(str(report.longrepr)[-4000:])

    def pytest_exception_interact(self, node, call, report):
        # Collection wraps top-level imports. Preserve the typed exception underneath.
        if call.when != "collect" or not call.excinfo:
            return
        error = call.excinfo.value
        if type(error).__name__ == "CollectError":
            error = error.__cause__ or error.__context__
        if isinstance(error, (ImportError, AttributeError)):
            self.data["collection_failure"] = {
                "exception": type(error).__name__,
                "message": str(error),
                "missing": missing_binding(error),
            }

    def pytest_runtest_makereport(self, item, call):
        if not call.excinfo:
            return
        error = call.excinfo.value
        frames = []
        tb = error.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            file = self.location(code.co_filename)
            if file:
                frames.append({"file": file, "line": tb.tb_lineno, "function": code.co_name})
            tb = tb.tb_next
        self.data.setdefault("failures", {})[call.when] = {
            "exception": type(error).__name__,
            "message": str(error),
            "frames": frames,
            "outside_checkout": bool(getattr(error, "outside_checkout", False)),
            "missing": missing_binding(error),
        }

    def pytest_runtest_logreport(self, report):
        if has_block_message((report.capstdout, report.capstderr)):
            self.data["offline_blocked"] = True
        self.data["phases"].append(
            {
                "phase": report.when,
                "outcome": report.outcome,
                "node": report.nodeid,
                "tail": str(report.longrepr or "")[-4000:],
            }
        )

    def tests(self):
        import pytest

        pytest.hookimpl(tryfirst=True)(type(self).pytest_runtest_makereport)
        # Do not import a peripheral just to label it. Its initialization may need a device.
        self.data["stubs"] = {name: "使用替身" for name in self.spec["stubs"]}
        config = self.spec["config"]
        if not config:
            fallback = Path(__file__).with_name("empty.ini")
            fallback.write_text("[pytest]\n", encoding="utf-8")
            config = str(fallback)
        args = [
            "-q",
            "--color=no",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            "--rootdir=.",
            "--confcutdir=.",
            "-c",
            config,
        ]
        if self.spec["collect"]:
            args.append("--collect-only")
        args.extend(self.spec["nodes"])
        with self.measure(), redirect_stderr(sys.stdout):
            self.data["returncode"] = int(pytest.main(args, plugins=[self]))

    def command(self, kind, name, args):
        sys.argv[:] = [name, *args]
        with self.measure():
            if kind == "script":
                sys.path.insert(0, str((self.root / name).parent))
                runpy.run_path(name, run_name="__main__")
            else:
                spec = importlib.util.find_spec(name)
                if spec is not None and spec.submodule_search_locations is not None:
                    spec = importlib.util.find_spec(name + ".__main__")
                if not spec or self.location(spec.origin) not in self.modules:
                    raise ImportError("Command entry outside selected revision")
                runpy.run_module(name, run_name="__main__", alter_sys=True)


def execute(offline, entries):
    root = Path(os.environ["PYTHONPATH"]).resolve()
    folder = Path(__file__).parent
    spec = json.loads((folder / "request.json").read_bytes())
    child = len(sys.argv) > 1
    dest = Path(sys.argv[1]) if child else folder / "result.json"
    observer = Observer(root, spec)
    if child:
        sys.path[:] = spec["paths"]
    else:
        spec["paths"] = sys.path[:]
        (folder / "request.json").write_text(json.dumps(spec), encoding="utf-8")
    restrict_writes(root, folder)
    try:
        with ExitStack() as stack:
            if child:
                offline(stack)
                observer.command(sys.argv[2], sys.argv[3], sys.argv[4:])
            else:
                allowed = entries(root, spec["modules"])
                offline(stack, allowed.permitted)
                allowed.install(stack)
                observer.tests()
    except Exception as exc:
        observer.data["errors"].append(f"{type(exc).__name__}: {exc}")
        if child:
            raise
    finally:
        dest.write_text(json.dumps(observer.data), encoding="utf-8")
