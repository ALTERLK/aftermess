"""Injected observer. Keep compatible with target interpreters from 3.9 onwards."""

import importlib
import json
import os
import runpy
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager, redirect_stderr
from functools import cache
from pathlib import Path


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
                raise PermissionError(f"Write outside temporary checkout: {file}")

    sys.addaudithook(audit)


class Observer:
    def __init__(self, root, spec):
        self.root = root
        self.spec = spec
        self.modules = spec["modules"]
        self.targets = spec["targets"]
        self.location = cache(self._location)
        self.lines = {file: set() for file in self.targets}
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

    def trace(self, frame, event, arg):
        if event != "call":
            return
        file = self.location(frame.f_code.co_filename)
        if file not in self.lines:
            return
        if frame.f_code.co_name == "<module>":
            self.origin(frame.f_globals.get("__name__", ""), frame.f_globals.get("__file__"))
        lines = self.lines[file]

        def observe(frame, event, arg):
            if event == "line":
                lines.add(frame.f_lineno)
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

    def pytest_collection_finish(self, session):
        self.data["items"] = [item.nodeid for item in session.items]
        self.data["config"] = str(session.config.inipath or "")

    def pytest_collectreport(self, report):
        if report.failed:
            self.data["errors"].append(str(report.longrepr)[-4000:])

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
        }

    def pytest_runtest_logreport(self, report):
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
        for name in self.spec["stubs"]:
            if any(m.split(".")[0] == name.split(".")[0] for m in self.modules.values()):
                raise ValueError("Substitute targets a project module: " + name)
            try:
                importlib.import_module(name)
            except (ImportError, OSError) as exc:
                self.data.setdefault("stubs", {})[name] = f"{type(exc).__name__}: {exc}"
            else:
                raise ValueError("Substitute targets an available module: " + name)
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
