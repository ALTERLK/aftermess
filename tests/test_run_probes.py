import hashlib
import json
import os
import sys
import venv
from datetime import datetime
from pathlib import Path

import pytest


def test_observations_and_isolation(prepared):
    b = prepared
    source = b.repo / "sample.py"
    source.write_bytes(b"VERSION = 999\n")
    worktrees = b.worktrees()
    b.probes(
        {
            "change.py": """\
from pathlib import Path
import os, sample
assert Path(sample.__file__).parent == Path(os.environ['PYTHONPATH'])
assert Path.cwd() == Path(sample.__file__).parent
assert not Path("sentinel").exists()
Path("sentinel").touch()
marker = Path(sample.__file__).with_name("marker")
assert not marker.exists()
marker.touch()
print(sample.VERSION)
""",
            "same.py": "print('一致')",
            "error.py": "import sample\nprint(sample.VERSION)\nraise ValueError(f'x\\ny{sample.VERSION}')",
            "types.py": "import sample\nraise (KeyError if sample.VERSION==1 else ValueError)('x')",
            "recover.py": "import sample\nif sample.VERSION==1: raise TypeError('bad')\nprint('ok')",
            "flaky.py": "from tempfile import gettempdir\nprint(gettempdir())",
            "exit.py": "raise SystemExit(3)",
        }
    )
    b.sheet()
    b.tool("lock_predictions", b.case)
    b.tool("run_probes", b.case)
    report = b.read("actual.json")
    lock = b.read("predictions.lock")
    assert (
        report["sha256"]
        == lock["sha256"]
        == hashlib.sha256((b.case / "predictions.yaml").read_bytes()).hexdigest()
    )
    assert report["locked_at"] == lock["locked_at"]
    assert datetime.fromisoformat(report["locked_at"]) <= datetime.fromisoformat(report["run_at"])
    assert Path(report["python_executable"]) == Path(sys.executable)
    assert report["python_version"] == sys.version.split()[0]
    data = report["probes"]
    assert {name: r["observed"] for name, r in data.items()} == {
        "change.py": "changed",
        "same.py": "unchanged",
        "error.py": "error",
        "types.py": "changed",
        "recover.py": "changed",
        "flaky.py": "unstable",
        "exit.py": "error",
    }
    for name, result in data.items():
        assert result["stable"] == (name != "flaky.py")
        assert len(result["old"]) == len(result["new"]) == 2
        assert not any(run["timeout"] for run in result["old"] + result["new"])
    assert data["same.py"]["new"][0]["stdout"].strip() == "一致"
    assert data["change.py"]["old"][0]["exit_code"] == 0
    assert data["error.py"]["message_differs"]
    assert data["error.py"]["new"][0]["exception"] == "ValueError"
    assert data["error.py"]["new"][0]["exit_code"] == 1
    assert data["exit.py"]["old"][0]["exit_code"] == 3
    baseline = (b.case / "baseline.txt").read_text(encoding="utf-8").replace("\\r\\n", "\\n")
    assert baseline.splitlines() == [
        'change.py → "1\\n" → "2\\n"',
        'recover.py → TypeError → "ok\\n"',
        "types.py → KeyError → ValueError",
    ]
    assert source.read_bytes() == b"VERSION = 999\n"
    b.tool("lock_predictions", b.case)
    assert b.read("predictions.lock") == lock
    assert not (b.repo / "sentinel").exists()
    assert b.git("rev-parse", "HEAD").decode().strip() == b.sha
    assert b.worktrees() == worktrees
    assert not list((b.root / ".worktrees").iterdir())


@pytest.mark.parametrize(
    ("envs", "requested", "selected"),
    [
        (["venv"], None, "venv"),
        (["venv", ".venv"], None, ".venv"),
        ([".venv", "custom env"], "custom env", "custom env"),
    ],
)
def test_interpreter_selection(single, envs, requested, selected):
    b = single
    relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    for name in envs:
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(b.repo / name)
    b.probes(
        {
            "probe.py": """\
import json, sample, sys
print(json.dumps([sys.executable, sys.prefix, sys.version.split()[0], sample.VERSION]))
"""
        }
    )
    b.tool("lock_predictions", b.case)
    args = ["--python", (b.repo / requested / relative).relative_to(b.root)] if requested else []
    b.tool("run_probes", b.case, *args)
    report = b.read("actual.json")
    expected = b.repo / selected
    assert Path(report["python_executable"]) == expected / relative
    assert report["python_version"] == sys.version.split()[0]
    for label, revision in (("old", 1), ("new", 2)):
        runs = report["probes"]["probe.py"][label]
        assert len(runs) == 2
        for run in runs:
            assert run["exit_code"] == 0
            executable, prefix, version, value = json.loads(run["stdout"])
            assert Path(executable) == Path(report["python_executable"])
            assert Path(prefix) == expected
            assert version == report["python_version"]
            assert value == revision


def test_invalid_python_does_not_fall_back_or_bypass_lock(single):
    b = single
    args = ["--python", b.root / "missing interpreter"]
    assert "predictions.lock" in b.tool("run_probes", b.case, *args, ok=False).stderr
    b.tool("lock_predictions", b.case)
    assert "missing interpreter" in b.tool("run_probes", b.case, *args, ok=False).stderr
    assert not (b.case / "actual.json").exists()
    assert not (b.root / ".worktrees").exists()


def test_lock_changed_mid_run_cleans_up_without_publishing(single):
    b = single
    original = b.worktrees()
    b.probes(
        {
            "probe.py": """\
from pathlib import Path
with (Path(__file__).parents[1] / "predictions.yaml").open("a") as stream:
    stream.write(" ")
"""
        }
    )
    b.tool("lock_predictions", b.case)
    assert "哈希不匹配" in b.tool("run_probes", b.case, ok=False).stderr
    assert not (b.case / "actual.json").exists()
    assert not (b.case / "baseline.txt").exists()
    assert b.worktrees() == original
    assert not list((b.root / ".worktrees").iterdir())


def test_real_ten_second_timeout(prepared):
    b = prepared
    worktrees = b.worktrees()
    b.probes(
        {
            "slow.py": """\
import sample, time
print('starting')
if sample.VERSION == 2:
    time.sleep(30)
"""
        }
    )
    b.sheet()
    b.tool("lock_predictions", b.case)
    b.tool("run_probes", b.case)
    result = b.read("actual.json")["probes"]["slow.py"]
    assert result["observed"] == "timeout"
    assert all(r["timeout"] and "starting" in r["stdout"] for r in result["new"])
    assert not any(r["timeout"] for r in result["old"])
    assert (b.case / "baseline.txt").read_bytes() == b""
    assert b.worktrees() == worktrees
    assert not list((b.root / ".worktrees").iterdir())
