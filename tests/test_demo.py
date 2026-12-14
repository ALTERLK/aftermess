"""Run a real two-commit review without any account or service."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aftermess import __main__ as cli
from aftermess import demo, model
from aftermess._git import git


def test_offline_review_and_reproduction(monkeypatch, tmp_path, capsys):
    def deny(*args, **kwargs):
        pytest.fail("Unexpected external request or settings lookup")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "outside"))
    monkeypatch.setenv("AFTERMESS_BASE_URL", "https://unrelated.invalid")
    monkeypatch.setenv("AFTERMESS_MODEL", "not-the-demo")
    monkeypatch.delenv("AFTERMESS_API_KEY", raising=False)
    monkeypatch.setattr(model, "local_settings", deny)
    before = {p.name: p.read_bytes() for p in demo.REPLIES.glob("*.json")}
    assert cli.main([]) == 0
    result = json.loads(capsys.readouterr().out)
    (card,) = result["cards"]
    assert result["status"] == "有卡"
    assert card["kind"] == "not_fixed" and card["quote"] == demo.EXPLANATION
    assert card["input"]["args"] == ["AUTO"]
    assert card["old"]["exception"] == card["new"]["exception"] == "ValueError"
    assert result["reproduce"] == "python -m aftermess demo --reproduce"
    assert before and before == {p.name: p.read_bytes() for p in demo.REPLIES.glob("*.json")}
    assert os.environ["GIT_DIR"] == str(tmp_path / "outside")
    assert os.environ["AFTERMESS_MODEL"] == "not-the-demo"
    assert "AFTERMESS_API_KEY" not in os.environ
    assert not list(tmp_path.iterdir())
    # A following Git command must still see the caller's original environment.
    monkeypatch.delenv("GIT_DIR")
    git(tmp_path, "init", "-q")


def test_example_script_runs_direct_checks_from_another_directory(tmp_path):
    script = Path(__file__).resolve().parents[1] / "examples/demo/run.py"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AFTERMESS_")}
    env["PYTHONPATH"] = str(Path(demo.__file__).resolve().parents[1])
    out = subprocess.run(
        [sys.executable, "-X", "utf8", script, "--reproduce"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=120,
        check=True,
    )
    lower, upper = json.loads(out.stdout)["checks"]
    assert lower["stable"] and upper["stable"]
    assert lower["input"] == "auto" and upper["input"] == "AUTO"
    assert lower["old"]["exception"] == "ValueError"
    assert lower["new"]["stdout"].strip() == "30" and lower["new"]["exit_code"] == 0
    assert upper["old"]["exception"] == upper["new"]["exception"] == "ValueError"
    assert not list(tmp_path.iterdir())


@pytest.fixture
def isolated_commits(monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


def test_missing_replies_cannot_contact_a_provider(monkeypatch, tmp_path, isolated_commits):
    monkeypatch.setattr(demo, "REPLIES", tmp_path / "empty")
    monkeypatch.setattr(model, "_post", lambda *_: pytest.fail("Unexpected network access"))
    monkeypatch.setenv("AFTERMESS_API_KEY", "ignored")
    monkeypatch.setenv("AFTERMESS_BASE_URL", "https://offline.invalid")
    monkeypatch.setenv("AFTERMESS_MODEL", "example")
    with pytest.raises(RuntimeError, match="Missing a bundled demo reply"):
        demo.run()
    assert os.environ["AFTERMESS_API_KEY"] == "ignored"
    assert not demo.REPLIES.exists()


def test_disposable_history_has_only_two_commits(isolated_commits):
    with demo.repository() as (repo, old, new):
        assert git(repo, "rev-list", "--count", "HEAD").strip() == b"2"
        assert git(repo, "log", "-1", "--format=%B").decode().strip() == demo.EXPLANATION
        assert git(repo, "show", f"{old}:delay.py").decode() == demo.BEFORE
        assert git(repo, "show", f"{new}:delay.py").decode() == demo.AFTER
        assert not git(repo, "remote")
    assert not repo.exists()
