import json
from dataclasses import replace
from threading import Barrier

import pytest

from aftermess import context, pipeline, runner
from aftermess.__main__ import main


def changed_modules(box):
    for n in (1, 2):
        body = f"def first(): return {n}\ndef second(): return {n}\n"
        (box.repo / "extra.py").write_text(body, encoding="utf8")
        box.git("add", "extra.py")
        revision = box.commit(body, f"Update both to {n}")
        if n == 1:
            old = revision
    return context.collect(box.repo, old, revision)


def test_parallel_import_once_per_revision_and_module(box, monkeypatch):
    ctx = changed_modules(box)
    # Four targets, two modules, and two labels for the same object.
    ctx = replace(ctx, new=ctx.old)
    rendezvous = Barrier(2, timeout=20)
    seen = set()
    run = runner.run_once

    def synchronized(script, tree, *args, timeout):
        assert timeout == 60
        seen.add(tree)
        rendezvous.wait()
        return run(script, tree, *args, timeout=timeout)

    monkeypatch.setattr(runner, "run_once", synchronized)
    rows = runner.preflight(box.repo, ctx)
    assert len(seen) == 2 and all(not t.exists() for t in seen)
    assert [row["module"] for row in rows] == ["extra", "sample"] * 2
    assert all(row["ok"] for row in rows)
    assert rows[0] == {**rows[2], "side": "old"}
    assert box.worktrees().count(b"worktree ") == 1


def test_budget_covers_both_revisions_and_does_not_start_late_jobs(box, monkeypatch, offline):
    ctx = changed_modules(box)
    clock = [0.0]
    allowed = []
    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])

    def consume(*args, timeout):
        allowed.append(timeout)
        clock[0] += timeout
        return {"timeout": True}

    monkeypatch.setattr(runner, "run_once", consume)
    options = offline()
    log = pipeline.Diagnostics()
    assert not pipeline.audit(
        box.repo,
        ctx.old,
        ctx.new,
        "Review.",
        import_limits=runner.ImportLimits(timeout=5, budget=7, workers=1),
        diagnostics=log,
        **options,
    )
    assert allowed == [5, 2]
    assert [r["elapsed_seconds"] for r in log.imports] == [5, 2, 0, 0]
    assert [r["timeout_kind"] for r in log.imports] == ["module"] + ["budget"] * 3
    assert log.status == "无法评估"
    assert "导入超时" in log.reason and "已用 7 秒" in log.reason
    assert len(log.unavailable_targets) == 4
    options["provider"].assert_not_called()
    assert box.worktrees().count(b"worktree ") == 1


def test_configurable_import_timeout_stops_slow_imports(box, offline):
    for n in (1, 2):
        body = f"import time\ntime.sleep(8)\ndef call(): return {n}\n"
        current = box.commit(body, f"Return {n}")
        if n == 1:
            old = current
    log = pipeline.Diagnostics()
    assert not pipeline.audit(
        box.repo,
        old,
        current,
        "Review.",
        diagnostics=log,
        import_limits=runner.ImportLimits(timeout=0.2),
        **offline(),
    )
    assert len(log.imports) == 2
    assert all(r["timeout_kind"] == "module" and r["elapsed_seconds"] >= 0.18 for r in log.imports)
    assert box.worktrees().count(b"worktree ") == 1


def test_command_propagates_import_limits(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)

    def audit(*args, import_limits, **options):
        assert import_limits == runner.ImportLimits(14, 45, 2)
        return []

    monkeypatch.setattr(pipeline, "audit", audit)
    assert (
        main(
            [
                "audit",
                ".",
                "old",
                "new",
                "Review.",
                "--import-timeout",
                "14",
                "--preflight-budget",
                "45",
                "--preflight-workers",
                "2",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["cards"] == []


@pytest.mark.parametrize("args", [{"timeout": float("inf")}, {"budget": -1}, {"workers": 0}])
def test_invalid_import_limits(args):
    with pytest.raises(ValueError):
        runner.ImportLimits(**args)
