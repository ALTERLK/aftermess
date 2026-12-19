"""Only exact, pinned host version commands may cross the offline process boundary."""

import json
import shutil
from dataclasses import replace

from aftermess import adapters, context, pipeline, runner
from aftermess.schema import Pair, Plan, Probe


def test_version_audit_in_imports_and_observations_without_extra_process_access(box):
    code = """\
import os, socket, subprocess, sys
query = subprocess.check_output(["git", "version"]).startswith(b"git version ")
def check():
    actual = subprocess.check_output([REAL_GIT, "--version"], executable=REAL_GIT, env={"PATH": "."})
    blocked = []
    for method in (
        lambda: subprocess.run(["git", "status"]),
        lambda: subprocess.run(["git", "version", "--build-options"]),
        lambda: subprocess.run(["git", "--version"], executable=sys.executable),
        lambda: subprocess.run([sys.executable, "--version"], executable=REAL_GIT),
        lambda: subprocess.run(["./git", "--version"]),
        lambda: subprocess.run(["git", "--version"], shell=True),
        lambda: subprocess.run("git --version"),
        lambda: os.system("git --version"),
        lambda: socket.getaddrinfo("127.0.0.1", 80),
    ):
        try:
            method()
        except PermissionError as error:
            blocked.append("Blocked by local offline run" in str(error))
        else:
            blocked.append(False)
    return [query, actual.startswith(b"git version "), blocked, 1]
""".replace("REAL_GIT", repr(shutil.which("git")))
    old = box.commit(code, "Original")
    new = box.commit(code.replace("blocked, 1", "blocked, 2"), "Updated")
    ctx = context.collect(box.repo, old, new)
    checks = runner.preflight(box.repo, ctx)
    assert len(checks) == 2
    assert all(r["ok"] and r["version_queries"] == [["git", "version"]] for r in checks)
    (target,) = ctx.targets
    probe = Probe(Plan(target.id), [], {})
    script = box.root / "guard.py"
    script.write_bytes(adapters.render(probe, ctx).encode())
    (pair,) = runner.run_pair(box.repo, old, new, [script])
    for i, side in enumerate((pair.old, pair.new), 1):
        for run in side:
            assert run["exit_code"] == 0, run
            assert json.loads(run["stdout"]) == [True, True, [True] * 9, i]
            assert run["version_queries"] == [["git", "version"], ["git", "--version"]]


def test_audit_metadata_is_recorded_even_if_it_differs_between_identical_runs():
    first = dict(stdout="1", exception=None, message=None, timeout=False, exit_code=0)
    query = [["git", "version"]]
    second = {**first, "version_queries": query}
    pair = Pair("p.py", [first, second], [first, first], True, "unchanged", False, "", "")
    probe = Probe(Plan("t"), [], {})
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [probe], [pair], {"t": "a.py:read"}, [], (), diagnostics=log, include_side_effects=True
    )
    assert log.status == "已检查无卡" and log.comparable_count == 1
    assert log.version_queries == [{"probe": "p.py", "side": "old", "trial": 2, "commands": query}]
    assert second["version_queries"] == query
    timeout = replace(pair, observed="timeout")
    skipped = pipeline.Diagnostics()
    assert not pipeline.review(
        [probe],
        [timeout],
        {"t": "a.py:read"},
        [],
        (),
        diagnostics=skipped,
        include_side_effects=True,
    )
    assert skipped.version_queries == log.version_queries
    assert skipped.status == "未覆盖" and "超时" in skipped.reason


def test_blocked_child_import_aborts_before_planning(box, offline):
    before = box.commit("def result(): return 1\n", "Initial")
    after = box.commit(
        "import subprocess\nsubprocess.run(['git','status'])\ndef result(): return 2\n", "Updated"
    )
    opts = offline()
    log = pipeline.Diagnostics()
    assert pipeline.audit(box.repo, before, after, "Check.", diagnostics=log, **opts) == []
    opts["provider"].assert_not_called()
    assert log.status == "无法评估" and "新版 sample" in log.reason
    assert "PermissionError" in log.reason and "Blocked by local offline run" in log.reason
    assert "version_queries" not in log.imports[1]
