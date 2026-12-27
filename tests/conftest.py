"""Exercise the command line in private directories with synthetic history."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, check=True, timeout=20
    ).stdout


class Sandbox:
    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.validation = root / "validation"
        self.tools = self.validation / "tools"
        self.case = self.validation / "cases" / "sample"
        self.home.mkdir()
        source = Path(__file__).resolve().parents[1] / "validation" / "tools"
        shutil.copytree(source, self.tools, ignore=shutil.ignore_patterns("__pycache__"))
        self.repo = root / "仓库 with space"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        self.parent = self.commit("VERSION = 1\n", "Initial")
        self.sha = self.commit(
            "VERSION = 2\n" + "# change\n" * 8,
            "Update module\n\n" + "z" * 100,
        )

    def commit(self, body, message):
        (self.repo / "sample.py").write_bytes(body.encode())
        git(self.repo, "add", "sample.py")
        git(self.repo, "commit", "-q", "--no-gpg-sign", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def tool(self, name, *args, ok=True):
        result = subprocess.run(
            [sys.executable, self.tools / f"{name}.py", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=100,
            env={
                **os.environ,
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            },
        )
        assert (result.returncode == 0) == ok, result.stderr or result.stdout
        assert "Traceback" not in result.stderr, result.stderr
        return result

    def probes(self, scripts):
        for name, code in scripts.items():
            (self.case / "probes" / name).write_text(code, encoding="utf-8")

    def sheet(self):
        # Synthetic rows only exercise the input contract. No case labels are inferred.
        rows = [
            {"probe": p.name, "expected": "unchanged", "confidence": 1, "note": None}
            for p in sorted((self.case / "probes").glob("*.py"))
        ]
        (self.case / "predictions.yaml").write_text(yaml.safe_dump(rows), encoding="utf-8")

    def read(self, name):
        return json.loads((self.case / name).read_bytes())

    def git(self, *args):
        return git(self.repo, *args)

    def worktrees(self):
        return git(self.repo, "worktree", "list", "--porcelain")


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


@pytest.fixture
def prepared(box):
    box.tool("new_case", box.repo, box.sha, "sample")
    return box


@pytest.fixture
def single(prepared):
    prepared.probes({"probe.py": "print(1)"})
    prepared.sheet()
    return prepared


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """Supply queued responses and isolated caches. Unexpected requests fail locally."""
    from unittest.mock import Mock

    from aftermess import model

    monkeypatch.setenv("AFTERMESS_BASE_URL", "https://offline.invalid/v1")
    monkeypatch.setenv("AFTERMESS_MODEL", "offline")
    monkeypatch.setenv("AFTERMESS_API_KEY", "placeholder")
    monkeypatch.setattr(model, "_post", Mock(side_effect=AssertionError("network disabled")))

    def configure(*answers):
        responses = [
            {"choices": [{"message": {"content": json.dumps(answer)}}]} for answer in answers
        ]
        fake = Mock(side_effect=responses)
        return {"provider": fake, "cache_dir": tmp_path / "isolated-cache"}

    return configure


@pytest.fixture
def review_context():
    from aftermess.schema import CallSite, Context, Definition, Target

    before = Definition("src/example.py", 1, "clean(x)", "def clean(x): return x")
    after = Definition("src/example.py", 2, "clean(x)", "def clean(x): return x.strip()")
    call = CallSite("old", "src/use.py", 3, "clean('a')")
    test = CallSite("new", "tests/test_clean.py", 8, "clean(' b ')")
    return Context(
        "old", "new", "unrelated patch", (Target("t1", "clean", before, after, (call,), (test,)),)
    )


@pytest.fixture
def simulated_checkout(monkeypatch, review_context):
    """Unit tests with no Git repository substitute both checkout stages."""
    from aftermess import pipeline

    monkeypatch.setattr(pipeline.context, "collect", lambda *args: review_context)
    monkeypatch.setattr(
        pipeline.runner,
        "preflight",
        lambda *args, **kwargs: [
            {"side": side, "file": "src/example.py", "module": "example", "ok": True}
            for side in ("old", "new")
        ],
    )
