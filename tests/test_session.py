"""Drive a local review session the way a host agent does: start, exercise, finish."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

QUOTE = "`slug` now strips surrounding whitespace and collapses repeated spaces into a single dash."


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=30)


@pytest.fixture
def toy(tmp_path):
    repo = tmp_path / "toy"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "text.py").write_text('def slug(title):\n    return title.lower().replace(" ", "-")\n')
    (repo / "tests" / "test_text.py").write_text(
        "from pkg.text import slug\n\n\ndef test_basic():\n    assert slug('A B') == 'a-b'\n"
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "toy"\nversion = "0.1"\n[tool.pytest.ini_options]\npythonpath = ["."]\n'
    )
    git(repo, "init", "-q")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--no-gpg-sign", "-m", "base")
    (repo / "pkg" / "text.py").write_text(
        'def slug(title):\n    title = title.strip()\n    return title.lower().replace(" ", "-")\n'
    )
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--no-gpg-sign", "-am", "fix")
    explanation = tmp_path / "explanation.md"
    explanation.write_text("Fix slug for messy titles.\n\n" + QUOTE + "\n", encoding="utf-8")
    return repo, explanation, tmp_path


def cli(repo, *args, ok=True):
    result = subprocess.run(
        [sys.executable, "-m", "aftermess", "session", "--repo", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    if ok is not None:
        assert (result.returncode == 0) is ok, result.stdout + result.stderr
    return result


def write(path, assertion):
    path.write_text(
        "from pkg.text import slug\n\n\ndef test_case():\n"
        f"    # Behavior: {QUOTE}\n    assert {assertion}\n",
        encoding="utf-8",
    )
    return str(path)


def test_session_round_trip(toy):
    repo, explanation, tmp = toy
    started = json.loads(
        cli(repo, "start", "--old", "HEAD~1", "--explanation", str(explanation),
            "--python", sys.executable, "--minutes", "5").stdout
    )
    assert started["changed_files"] == ["pkg/text.py"]
    try:
        cli(repo, "start", "--old", "HEAD~1", "--explanation", str(explanation), ok=False)
        core = json.loads(
            cli(repo, "exercise", "--quote", QUOTE, "--file", "pkg/text.py",
                "--input", "slug('  A B  ')", "--expected", "a-b",
                "--source", write(tmp / "t1.py", "slug('  A B  ') == 'a-b'")).stdout
        )
        assert (core["id"], core["new"]["status"], core["old"]["status"]) == ("p001", "passed", "failed")
        gap = json.loads(
            cli(repo, "exercise", "--quote", QUOTE, "--file", "pkg/text.py",
                "--input", "slug('A   B')", "--expected", "a-b with one dash",
                "--source", write(tmp / "t2.py", "slug('A   B') == 'a-b'"),
                "--core-id", "p001", "--cue", "collapses repeated spaces",
                "--dimension", "repeated inner spaces").stdout
        )
        assert gap["new"]["status"] == "failed" and "hint" in gap
        broken = json.loads(
            cli(repo, "exercise", "--quote", QUOTE, "--file", "pkg/text.py",
                "--input", "no assertion note", "--expected", "rejected",
                "--source", str(_plain(tmp / "t3.py"))).stdout
        )
        assert broken["reason"] and "repair-of" in broken["hint"]
    except BaseException:
        cli(repo, "stop", ok=None)
        raise
    out = cli(repo, "finish").stdout
    assert "说法没有做到，两版结果相同" in out and "slug('A   B')" in out
    saved = Path(git(repo, "rev-parse", "--absolute-git-dir").stdout.decode().strip()) / "aftermess"
    assert (saved / "tests" / "tests" / "test_aftermess_p002.py").exists()
    assert json.loads((saved / "checklist.json").read_text(encoding="utf-8"))["counts"]["按说法生效"] == 1
    assert git(repo, "status", "--porcelain").stdout == b""
    cli(repo, "status", ok=False)


def _plain(path):
    path.write_text("from pkg.text import slug\n\n\ndef test_case():\n    assert slug('x') == 'x'\n")
    return path


def test_snapshot_keeps_head_and_index(toy):
    from aftermess.session import snapshot

    repo, _, _ = toy
    (repo / "pkg" / "text.py").write_text("def slug(title):\n    return title\n")
    (repo / "pkg" / "extra.py").write_text("VALUE = 1\n")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    before = git(repo, "status", "--porcelain").stdout
    commit = snapshot(repo)
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert git(repo, "status", "--porcelain").stdout == before
    assert git(repo, "rev-parse", f"{commit}^").stdout.strip() == head
    assert git(repo, "show", f"{commit}:pkg/extra.py").stdout == b"VALUE = 1\n"
    assert git(repo, "show", f"{commit}:pkg/text.py").stdout == b"def slug(title):\n    return title\n"


def test_temp_directory_behind_symlink(tmp_path):
    from aftermess import runner
    from aftermess.verification import source

    real = tmp_path / "private-var"
    real.mkdir()
    link = tmp_path / "var"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    with runner._run_directory(link, "old-") as tree:
        (tree / "mod.py").write_text("X = 1\n", encoding="utf-8")
        assert source.read(tree, "mod.py") == "X = 1\n"
