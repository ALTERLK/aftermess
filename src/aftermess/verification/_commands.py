"""Constrain command tests to an entry in this checkout under the same offline guard."""

import os
import subprocess
import sys
import threading
from pathlib import Path
from tempfile import mkstemp
from unittest.mock import patch


class Entries:
    def __init__(self, root, modules):
        self.root = root
        self.modules = modules
        self.binary = sys.executable
        self.env = os.environ.copy()
        self.spawn = subprocess.Popen
        self.pending = threading.local()

    def permitted(self, executable, argv, cwd, environ):
        expected = getattr(self.pending, "request", None)
        if expected is None or executable != self.binary or cwd != str(self.root):
            return False
        command, env = expected
        return environ is env and (argv == command or argv == subprocess.list2cmdline(command))

    def entry(self, args):
        if len(args) < 2:
            return None
        if args[1] == "-m" and len(args) > 2:
            name = args[2]
            if not all(part.isidentifier() for part in name.split(".")):
                return None
            for file, module in self.modules.items():
                if module in (name, name + ".__main__") and Path(file).name != "__init__.py":
                    return ["module", name, *args[3:]]
        elif not args[1].startswith("-"):
            path = (self.root / args[1]).resolve()
            if path.is_relative_to(self.root):
                file = path.relative_to(self.root).as_posix()
                if file in self.modules:
                    return ["script", file, *args[2:]]
        return None

    def install(self, stack):
        fallback = subprocess.Popen

        def launch(args, *rest, **options):
            if (
                not isinstance(args, (list, tuple))
                or not args
                or os.fsdecode(args[0]) != self.binary
            ):
                return fallback(args, *rest, **options)
            entry = self.entry([os.fsdecode(a) for a in args])
            if (
                not entry
                or rest
                or options.get("cwd")
                and Path(options["cwd"]).resolve() != self.root
                or options.keys()
                - {
                    "stdin",
                    "stdout",
                    "stderr",
                    "cwd",
                    "text",
                    "encoding",
                    "errors",
                    "universal_newlines",
                    "bufsize",
                    "shell",
                    "env",
                }
                or options.get("shell")
                or options.get("env") is not None
            ):
                raise PermissionError("Blocked by local offline run: subprocess.Popen")
            fd, path = mkstemp(dir=Path(__file__).parent, suffix=".child")
            os.close(fd)
            command = [self.binary, "-I", "-B", "-X", "utf8", "-u", __file__, path, *entry]
            options.update(cwd=str(self.root), executable=self.binary, env=self.env.copy())
            self.pending.request = (command, options["env"])
            try:
                return self.spawn(command, **options)
            finally:
                del self.pending.request

        stack.enter_context(patch.object(subprocess, "Popen", launch))
