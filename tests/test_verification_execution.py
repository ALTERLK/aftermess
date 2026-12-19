from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from aftermess import budget, context, runner
from aftermess.verification import execution, source


def history(box, extra=None):
    for file, body in (extra or {}).items():
        path = box.repo / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        box.git("add", file)
    old = box.commit("def plus(n):\n    return n + 2\n", "Original calculation")
    new = box.commit("def plus(n):\n    return n + 1\n", "Change increment")
    return old, new


@contextmanager
def checkouts(box, commits):
    initial = box.worktrees()
    ctx = context.collect(box.repo, *commits)
    with runner._checkouts(box.repo, commits, box.root / "runs") as (trees, defaults):
        sides = source.revisions(box.repo, ctx, trees)
        deadline = budget.Schedule().deadline
        yield [
            execution.Checkout(
                box.repo, tree, runner.select_python(box.repo), side, env, deadline, 30
            )
            for tree, side, env in zip(trees, sides, defaults, strict=True)
        ]
    assert box.worktrees() == initial


def trial(checkout, body, stubs=()):
    file = "checks/test_aftermess_p001.py"
    return checkout.invoke(
        [file + "::test_it"],
        generated=file,
        source=body,
        stubs=stubs,
    )


def test_preflight_configuration_and_trace(box):
    pair = history(
        box,
        {
            "setup.cfg": "[tool:pytest]\ntestpaths = checks\npython_files = verify_*.py\n",
            "checks/conftest.py": "import pytest\n@pytest.fixture\ndef amount(): return 3\n",
            "checks/verify_value.py": "from sample import plus\ndef test_ok(): assert plus(2) > 0\n",
        },
    )
    with checkouts(box, pair) as (before, after):
        info = {}
        assert after.check(info, after.deadline) == ["checks/verify_value.py"]
        assert info["collection"]["config"].endswith("setup.cfg")
        assert info["runs"][0]["status"] == "passed"
        body = "from sample import plus\ndef test_it(amount):\n    assert plus(amount) == 4\n"
        new, old = (trial(c, body) for c in (after, before))
        assert new["status"] == "passed", new
        assert old["status"] == "failed", old
        assert old["exception"] == "AssertionError"
        assert new["blocks"] == [["sample.py", 2, 2]]
        assert Path(new["imports"]["sample"]).parent == after.tree
        assert not list(after.tree.rglob("test_aftermess_*.py"))


def test_preflight_retries_a_different_suite_with_private_home_and_temp(box):
    outside = box.root / "persistent"
    blocked = f"    open({str(outside)!r}, 'w').close()\n"
    pair = history(
        box,
        {
            "test_sample.py": (
                "from sample import plus\ndef test_first():\n"
                + blocked
                + "def test_again():\n"
                + blocked
            ),
            "test_other.py": """
import os, tempfile
from pathlib import Path
from sample import plus

def test_other():
    folder = Path(tempfile.gettempdir()).resolve()
    assert folder == Path(os.environ['HOME']).resolve() == Path(os.environ['TMP']).resolve()
    assert folder.parent == Path.cwd().parent
    (folder / 'note').write_text(str(plus(1)))
""",
        },
    )
    with checkouts(box, pair) as (_, after):
        info = {}
        after.revision = replace(after.revision, related=("test_sample.py", "test_other.py"))
        after.check(info, after.deadline)
        denied, accepted = info["runs"]
        assert denied["outside_checkout"] and accepted["status"] == "passed"
        assert accepted["node"].endswith("::test_other")
        assert not outside.exists()


def test_preflight_caps_denials_and_does_not_mask_real_permission_errors(box):
    outside = box.root / "untouched"
    tests = "".join(f"def test_{i}(): open({str(outside)!r}, 'w').close()\n" for i in range(4))
    pair = history(box, {"test_sample.py": tests})
    with checkouts(box, pair) as (_, after):
        info = {}
        with pytest.raises(execution.PreflightFailure, match="Write outside"):
            after.check(info, after.deadline)
        assert len(info["runs"]) == 3 and not outside.exists()
    path = box.repo / "test_sample.py"
    path.write_text("def test_read(): raise PermissionError('denied')\ndef test_ok(): pass\n")
    box.git("add", path.name)
    commits = pair[1], box.commit("def plus(n): return n\n", "Read a protected resource")
    with checkouts(box, commits) as (_, after):
        info = {}
        with pytest.raises(execution.PreflightFailure, match="denied"):
            after.check(info, after.deadline)
        assert len(info["runs"]) == 1


def test_empty_repository_and_isolated_command(box):
    (box.root / "pytest.ini").write_text("[pytest]\naddopts = --invalid-parent-option\n")
    pair = history(box, {"app.py": "from sample import plus\nprint(plus(3))\n"})
    with checkouts(box, pair) as (_, after):
        note = {}
        assert after.check(note, after.deadline) == []
        assert "未收集" in note["note"]
        command = """import subprocess, sys
def test_it():
    p = subprocess.run([sys.executable, "-m", "app"], capture_output=True, text=True)
    assert (p.returncode, p.stdout.strip()) == (0, "4"), p.stderr
"""
        run = trial(after, command)
        assert run["status"] == "passed", run
        assert run["blocks"] == [["sample.py", 2, 2]]
        blocked = trial(after, command.replace('"-m", "app"', '"-c", "print(4)"'))
        assert "Blocked by local offline" in blocked["tail"]
        assert blocked["status"] == "invalid"
        network = trial(
            after, "import socket\ndef test_it(): socket.getaddrinfo('offline.invalid', 80)"
        )
        assert "Blocked by local offline" in network["tail"]
        escaped = box.root / "no-write.txt"
        write = trial(after, f"def test_it(): open({str(escaped)!r}, 'w').close()")
        assert "Write outside" in write["tail"]
        assert not escaped.exists()


def test_bad_collection_and_outside_import_are_environment_failures(box):
    pair = history(box, {"test_sample.py": "import absent_module_for_collection\n"})
    with checkouts(box, pair) as (_, after):
        with pytest.raises(execution.PreflightFailure, match="absent_module_for_collection"):
            after.check({}, after.deadline)
        with pytest.raises(execution.PreflightFailure, match="outside selected"):
            trial(
                after,
                f"import sys\nsys.path.insert(0, {str(box.repo)!r})\n"
                "import sample\ndef test_it(): assert sample.plus(1) == 2\n",
            )


def test_available_peripheral_can_be_substituted_without_replacing_changed_module(box):
    pair = history(box)
    with checkouts(box, pair) as (_, after):
        body = """import sample, shutil
def test_it(monkeypatch):
    monkeypatch.setattr(shutil, 'get_terminal_size', lambda: (1, 4))
    assert sample.plus(shutil.get_terminal_size()[0]) == 2
"""
        declared = trial(after, body, ["shutil.get_terminal_size"])
        assert declared["status"] == "passed" and "shutil.get_terminal_size" in declared["stubs"]
        with pytest.raises(ValueError, match="被改实现"):
            trial(after, body, ["sample"])


def test_module_change_and_project_frame(box):
    old = box.commit("DEFAULT = 10\ndef value(n): return n / DEFAULT\n", "Initial scale")
    new = box.commit("DEFAULT = 0\ndef value(n): return n / DEFAULT\n", "Reset scale")
    with checkouts(box, (old, new)) as (_, after):
        result = trial(after, "import sample\ndef test_it(): assert sample.value(3) > 0")
        assert result["status"] == "failed"
        assert result["changed_frame"] and result["blocks"] == [["sample.py", 1, 1]]
        assert result["frames"][-1]["file"] == "sample.py"
        invalid = trial(after, "import sample\ndef test_it(): assert missing_variable > 0")
        assert invalid["status"] == "invalid"
        assert not invalid["changed_frame"]


def test_interpreter_without_test_dependencies_fails_before_planning(box, tmp_path):
    import venv

    env = tmp_path / "clean_env"
    venv.EnvBuilder(with_pip=False).create(env)
    python = next(p for p in (env / "Scripts/python.exe", env / "bin/python") if p.exists())
    with checkouts(box, history(box)) as (_, after):
        after.python = python
        with pytest.raises(execution.PreflightFailure, match="ModuleNotFoundError"):
            after.check({}, after.deadline)
