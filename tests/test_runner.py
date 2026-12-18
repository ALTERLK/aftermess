import os
import sys
import venv
from pathlib import Path
from unittest.mock import Mock

import pytest

from aftermess import runner


def test_transient_windows_lock_retries_cleanup_only(monkeypatch, tmp_path):
    folder = Mock()
    folder.name = str(tmp_path)
    locked = PermissionError("busy")
    locked.winerror = 32
    folder.cleanup.side_effect = [locked, None]
    monkeypatch.setattr(runner, "TemporaryDirectory", lambda **kw: folder)
    monkeypatch.setattr(runner.time, "sleep", Mock())
    with runner._run_directory(tmp_path) as directory:
        assert directory == tmp_path
    assert folder.cleanup.call_count == 2

    folder.cleanup.reset_mock()
    folder.cleanup.side_effect = locked
    with pytest.raises(PermissionError):
        with runner._run_directory(tmp_path):
            pass
    assert folder.cleanup.call_count == 6

    folder.cleanup.reset_mock()
    folder.cleanup.side_effect = PermissionError("unrelated")
    with pytest.raises(PermissionError, match="unrelated"):
        with runner._run_directory(tmp_path):
            pass
    folder.cleanup.assert_called_once()


def test_unregistered_empty_tree_can_be_used_again_after_a_transient_lock(tmp_path, monkeypatch):
    checkout = tmp_path / "tree"
    checkout.mkdir()
    git = Mock(side_effect=[ValueError("failed to delete: Permission denied"), b"worktree other\0"])
    monkeypatch.setattr(runner, "git", git)
    real = Path.rmdir
    attempts = []

    def unlock(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError("busy")
        return real(path)

    monkeypatch.setattr(Path, "rmdir", unlock)
    monkeypatch.setattr(runner.time, "sleep", Mock())
    runner._remove_worktree(tmp_path, checkout)
    assert not checkout.exists() and attempts == [checkout, checkout] and git.call_count == 2


def test_registered_directory_is_retried_without_direct_removal(tmp_path, monkeypatch):
    record = b"worktree " + os.fsencode(tmp_path) + b"\0HEAD abcd\0"
    git = Mock(side_effect=[ValueError("Permission denied"), record, b""])
    monkeypatch.setattr(runner, "git", git)
    monkeypatch.setattr(runner.time, "sleep", Mock())
    runner._remove_worktree(tmp_path, tmp_path)
    assert git.call_count == 3 and git.call_args_list[-1] == git.call_args_list[0]
    assert tmp_path.is_dir()
    git.side_effect = ValueError("invalid revision")
    with pytest.raises(ValueError, match="invalid revision"):
        runner._remove_worktree(tmp_path, tmp_path)
    assert git.call_count == 4


def test_unregistered_directory_with_files_is_not_erased(tmp_path, monkeypatch):
    git = Mock(side_effect=[ValueError("Permission denied"), b""])
    monkeypatch.setattr(runner, "git", git)
    keep = tmp_path / "keep"
    keep.write_bytes(b"data")
    with pytest.raises(OSError):
        runner._remove_worktree(tmp_path, tmp_path)
    assert keep.read_bytes() == b"data"


def test_run_pair_supports_non_adjacent_revisions_in_either_order(box, monkeypatch):
    box.commit("VERSION = 3\n", "Third")
    (box.repo / "sample.py").write_bytes(b"VERSION = 999\n")
    before = box.git("status", "--porcelain")
    trees = box.worktrees()
    script = box.root / "probe 01.py"
    script.write_text(
        "import os, sample\nprint(sample.VERSION, 'AFTERMESS_API_KEY' in os.environ)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AFTERMESS_API_KEY", "test-token")
    destination = box.root / "runs"
    pairs = runner.run_pair(
        box.repo,
        "HEAD",
        box.parent[:10],
        [script],
        python=sys.executable,
        worktrees_dir=destination,
    )
    (pair,) = pairs
    assert pair.name == script.name
    assert [run["stdout"] for run in pair.old] == ["3 False" + os.linesep] * 2
    assert [run["stdout"] for run in pair.new] == ["1 False" + os.linesep] * 2
    assert pair.stable and pair.observed == "changed" and not pair.message_differs
    assert Path(pair.python_executable).samefile(sys.executable)
    assert pair.python_version == sys.version.split()[0]
    assert box.git("status", "--porcelain") == before
    assert (box.repo / "sample.py").read_bytes() == b"VERSION = 999\n"
    assert box.worktrees() == trees
    assert not list(destination.iterdir())


def test_runner_removes_both_trees_after_interrupted_run(box, monkeypatch):
    trees = box.worktrees()
    script = box.root / "p.py"
    script.write_bytes(b"print(42)")
    root = box.root / "runs"

    def interrupt(*args):
        assert box.worktrees().count(b"worktree ") == 3
        raise RuntimeError("interrupted")

    monkeypatch.setattr(runner, "run_once", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        runner.run_pair(box.repo, box.sha, box.parent, [script], worktrees_dir=root)
    assert box.worktrees() == trees
    assert not list(root.iterdir())


def test_bad_revision_or_duplicate_script_name_does_not_create_worktrees(box):
    script = box.root / "p.py"
    script.write_bytes(b"pass")
    trees = box.worktrees()
    with pytest.raises(ValueError):
        runner.run_pair(box.repo, "unknown-ref", box.sha, [script])
    with pytest.raises(ValueError, match="unique"):
        runner.run_pair(box.repo, box.parent, box.sha, [script, script])
    assert box.worktrees() == trees


def test_target_environment_cannot_supply_missing_module_from_the_live_src_tree(box):
    source = box.repo / "src"
    source.mkdir()
    module = source / "added_module.py"
    module.write_bytes(b"VERSION = 3\n")
    box.git("add", "src/added_module.py")
    sha = box.commit("VERSION = 3\n", "Add package")
    module.write_bytes(b"VERSION = 999\n")

    env = box.repo / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(env)
    site = next(env.rglob("site-packages"))
    (site / "editable.pth").write_text(str(source) + "\n", encoding="utf-8")
    probe = box.root / "probe.py"
    probe.write_text(
        "from pathlib import Path\nimport sys\n"
        f"assert Path({str(source)!r}) not in map(Path, sys.path)\n"
        "import added_module\nprint(added_module.VERSION)\n",
        encoding="utf-8",
    )
    (pair,) = runner.run_pair(box.repo, box.sha, sha, [probe])
    assert [run["exception"] for run in pair.old] == ["ModuleNotFoundError"] * 2
    assert [run["stdout"].strip() for run in pair.new] == ["3"] * 2
    assert pair.stable and pair.observed == "changed"
