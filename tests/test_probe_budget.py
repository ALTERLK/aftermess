"""Synthetic checks for per-revision startup costs and complete comparisons."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from aftermess import adapters, budget, model, pipeline, recordings, regression, runner
from aftermess.schema import Check, Claim, Definition, Entry, Mutation, Plan, Probe


def test_limits_follow_the_entry_actually_imported_on_each_side(review_context):
    def point(path):
        return Definition(path, 1, "lookup(x)", "def lookup(x): return x")

    front = Entry("public", "front.py", "lookup", ("t1",), point("older.py"), point("front.py"))
    ctx = replace(review_context, entries=(front,))
    plan = Plan("t1", adapter="public", entry=front.id, args=["a"])
    files = {}
    checked, _ = adapters.prepare(Probe(plan, plan.args, {}), ctx, imports=files)
    assert files == {"old": {"older.py"}, "new": {"front.py"}}
    schedule = budget.Schedule(
        imports={
            ("old", "src/example.py"): 90,
            ("old", "older.py"): 20,
            ("new", "front.py"): 25,
        }
    )
    schedule.add("sample", checked, True, files, ("old", "new"), 10)
    window = schedule.windows["sample"]
    assert (window.old, window.new) == (34, 40)
    assert window.required(False) == 148
    assert window.required(True) == 216

    plan = Plan("t1", args=["x"])
    files = {}
    checked, _ = adapters.prepare(Probe(plan, plan.args, {}), ctx, imports=files)
    schedule.add("direct", checked, True, files, ("old", "new"), 10)
    direct = schedule.windows["direct"]
    assert (direct.old, direct.new) == (75, 10)


def test_repeated_entry_in_a_scene_is_charged_once():
    config = {
        "adapter": "scenario",
        "bindings": {"a": {"file": "unused.py"}},
        "calls": [{"op": "http"}, {"op": "http"}, {"op": "cli"}],
        "entries": {
            "0": {"bindings": {"a": {"file": "web.py"}}},
            "1": {"bindings": {"a": {"file": "web.py"}}},
            "2": {"command": {"file": "tool.py"}},
        },
    }
    assert adapters._import_files(config, "a") == {"web.py", "tool.py"}


def test_budget_prioritizes_repair_seeds_preserves_order_and_replays(box, monkeypatch):
    old = box.commit("def label(x): return x\n", "Plain")
    new = box.commit("def label(x): return x.upper()\n", "Upper case")
    fix = Claim("a", "Fix small labels.", "fix", "t1", "labels", "upper case")
    seed = Plan(
        "t1",
        fix.id,
        args=["ab"],
        check=Check("no_error"),
        mutations=(Mutation("args[0]", "upper"),),
    )
    other = replace(seed, args=["cd"])
    plans = [Plan("t1", args=["ordinary"]), seed, other]
    clock = [0.0]
    runs = []
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])
    # Two completed pairs cost 104 seconds, after five seconds of startup checks.
    monkeypatch.setattr(budget, "CASE_SECONDS", 110 + budget.CLEANUP_SECONDS)
    monkeypatch.setattr(pipeline.claims, "extract_with_fields", lambda *a, **kw: ([fix], ()))
    monkeypatch.setattr(pipeline.generate, "plan", lambda *a, **kw: plans)

    def observe(script, tree, python, repo, sha, env, *, timeout):
        if script.name == "import_check.py":
            clock[0] += 1 if sha == old else 4
            text = json.dumps(["sample", "sample.py"])
        else:
            runs.append((script.name, sha, timeout))
            clock[0] += timeout
            text = "1"
        return dict(exit_code=0, stdout=text, timeout=False, exception=None, message=None)

    monkeypatch.setattr(runner, "run_once", observe)
    report = pipeline.audit(
        box.repo,
        old,
        new,
        fix.quote,
        plan_only=True,
        include_side_effects=True,
        import_limits=runner.ImportLimits(workers=1),
    )
    assert runs == [
        (name, rev, timeout)
        for name in ("p002.py", "p004.py")
        for rev, timeout in ((old, 11.2), (new, 14.8))
        for _ in range(2)
    ]
    raw = json.loads(json.dumps(report.as_dict()))
    assert raw["budget_skipped_count"] == 3
    assert raw["budget_skipped_variants"] == 2
    assert [i["name"] for i in raw["issues"] if i["stage"] == "budget"] == [
        "p001.py",
        "p003.py",
        "p005.py",
    ]
    log = pipeline.Diagnostics()
    regression._recorded(
        raw, {"parent": old, "commit": new}, fix.quote, log, include_side_effects=True
    )
    assert log.comparable_count == 2 and not log.unavailable
    summary = regression.Report([regression.CaseResult("sample", [], diagnostics=log)])
    assert "3（变体 2）" in summary.markdown()
    raw["issues"] = [i for i in raw["issues"] if i.get("name") != "p003.py"]
    with pytest.raises(ValueError):
        recordings.read(raw, old, new, fix.quote)
    assert box.worktrees().count(b"worktree ") == 1


def test_budget_cannot_turn_a_partial_pair_into_a_timeout(box, monkeypatch):
    script = box.root / "number.py"
    script.write_bytes(b"print(1)")
    clock = [0.0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    window = budget.Window(10, 10, (False, False, False))
    schedule = budget.Schedule(deadline=40, windows={script.name: window})

    def spend(*args, timeout):
        clock[0] += timeout + 1
        return dict(exit_code=0, stdout="1", timeout=False, exception=None, message=None)

    monkeypatch.setattr(runner, "run_once", spend)
    assert runner.run_pair(box.repo, box.parent, box.sha, [script], schedule=schedule) == []
    assert schedule.skipped == {script.name}
    assert clock[0] == 33 and box.worktrees().count(b"worktree ") == 1


def test_budget_exhausted_before_any_pair_does_not_imply_a_clean_review(
    tmp_path, monkeypatch, simulated_checkout
):
    monkeypatch.setattr(budget, "CASE_SECONDS", budget.CLEANUP_SECONDS + 5)
    monkeypatch.setattr(pipeline.claims, "extract_with_fields", lambda *a, **kw: ([], ()))
    monkeypatch.setattr(pipeline.generate, "plan", lambda *a, **kw: [Plan("t1", args=["one"])])
    log = pipeline.Diagnostics()
    assert not pipeline.audit(
        tmp_path, "a", "b", "Note.", include_side_effects=True, diagnostics=log
    )
    assert log.status == "未覆盖" and "预算不足未执行 1 条" in log.reason
    assert log.as_dict()["budget_skipped_count"] == 1
    assert not log.unavailable


def test_short_planning_budget_prevents_retries_and_late_requests(monkeypatch):
    clock = [10]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    post = Mock(side_effect=ConnectionError)
    monkeypatch.setattr(model, "_post", post)
    with pytest.raises(budget.Exhausted):
        model.until(None, 12)("endpoint", "placeholder", {})
    assert post.call_count == 1
    assert model._timeout(60, 12) == 2
    provider = Mock()
    with pytest.raises(budget.Exhausted):
        model.until(provider, 10)("endpoint", "placeholder", {})
    provider.assert_not_called()


def test_upgrade_allots_two_writer_trials_and_reads_each_version(box, monkeypatch):
    script = box.root / "upgrade.py"
    script.write_text(runner.UPGRADE, encoding="utf8")
    monkeypatch.setattr(budget, "monotonic", lambda: 0.0)
    window = budget.Window(13, 17, (False, False, False))
    attempts = []

    def run(script, tree, python, repo, sha, env, *, timeout, phase, state):
        attempts.append((sha, phase, timeout))
        return dict(exit_code=0, stdout="1", timeout=False, exception=None, message=None)

    monkeypatch.setattr(runner, "run_once", run)
    for seconds in (85, 86):
        schedule = budget.Schedule(deadline=seconds, windows={script.name: window})
        pairs = runner.run_pair(box.repo, box.parent, box.sha, [script], schedule=schedule)
        if seconds == 85:
            assert not attempts and not pairs and schedule.skipped == {script.name}
        else:
            assert len(pairs) == 1 and not schedule.skipped
            assert (
                attempts
                == [
                    (box.parent, "write", 13),
                    (box.parent, "read", 13),
                    (box.sha, "read", 17),
                ]
                * 2
            )
