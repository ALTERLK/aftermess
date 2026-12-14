"""Build a disposable two-commit example. No request can leave this demo."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from . import cards, pipeline, runner
from ._git import git, resolve_commit
from .environment import system_env

EXPLANATION = "等待秒数解析器不再因任意大小写的 auto 而报错。"
BEFORE = """\
def delay(text: str) -> int:
    return int(text)
"""
AFTER = """\
def delay(text: str) -> int:
    if text == "auto":
        return 30
    return int(text)
"""
REPLIES = Path(__file__).with_name("demo_replies")


def launch(reproduce: bool = False) -> dict:
    """Run in a separate process, ignoring settings for real repositories and services."""
    env = system_env()
    env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR"), gettempdir()))
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "AFTERMESS_BASE_URL": "https://offline.invalid/v1",
            "AFTERMESS_MODEL": "example",
            "AFTERMESS_API_KEY": "unused",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
    )
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "lk"
        env[f"GIT_{role}_EMAIL"] = "136357388+ALTERLK@users.noreply.github.com"
        env[f"GIT_{role}_DATE"] = "2001-01-01T00:00:00Z"
    command = [sys.executable, "-P", "-X", "utf8", "-m", "aftermess.demo"]
    if reproduce:
        command.append("--reproduce")
    proc = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", timeout=180)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f"Demo exited with {proc.returncode}")
    return json.loads(proc.stdout)


@contextmanager
def repository():
    """Confine both commits and all worktrees to this invocation."""
    with TemporaryDirectory(prefix="aftermess-demo-") as folder:
        repo = Path(folder) / "example"
        repo.mkdir()
        git(repo, "init", "-q", "--template=", "-b", "main")
        for source, message in ((BEFORE, "Parse a delay in seconds"), (AFTER, EXPLANATION)):
            (repo / "delay.py").write_bytes(source.encode())
            git(repo, "add", "delay.py")
            git(repo, "commit", "-q", "--no-gpg-sign", "-m", message)
        yield repo, resolve_commit(repo, "HEAD^"), resolve_commit(repo, "HEAD")


def _offline(*_):
    raise RuntimeError("Missing a bundled demo reply. Offline mode forbids network access.")


def run() -> dict:
    """Use only cached planning replies. Both revisions really run."""
    with repository() as (repo, old, new):
        log = pipeline.Diagnostics()
        found = pipeline.audit(
            repo,
            old,
            new,
            EXPLANATION,
            python=sys.executable,
            provider=_offline,
            cache_dir=REPLIES,
            worktrees_dir=repo.parent / "trees",
            diagnostics=log,
        )
        return {
            "demo": "合成演示 · 离线",
            **log.outcome(found),
            "cards": [cards.as_dict(card) for card in found],
            "reproduce": "python -m aftermess demo --reproduce",
        }


def reproduce() -> dict:
    """Check both spellings directly, without claim extraction or comparison."""
    with repository() as (repo, old, new):
        examples = ("auto", "AUTO")
        scripts = []
        for text in examples:
            path = repo.parent / f"check_{len(scripts)}.py"
            path.write_bytes(f"from delay import delay\nprint(delay({text!r}))\n".encode())
            scripts.append(path)
        pairs = runner.run_pair(
            repo, old, new, scripts, python=sys.executable, worktrees_dir=repo.parent / "trees"
        )
        return {
            "checks": [
                {"input": text, "old": pair.old[0], "new": pair.new[0], "stable": pair.stable}
                for text, pair in zip(examples, pairs, strict=True)
            ]
        }


if __name__ == "__main__":
    try:
        result = reproduce() if sys.argv[1:] == ["--reproduce"] else run()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    print(json.dumps(result))
