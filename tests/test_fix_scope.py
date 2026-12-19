"""Check the review boundary before planning, after replay and at scoring."""

import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from aftermess import __main__ as cli
from aftermess import claims, generate, model, pipeline, recordings, regression, runner
from aftermess.schema import Check, Claim, Pair, Plan, Probe

FIX = Claim("k", "Blank names no longer crash.", "fix", "t1", "blank names", "no crash")
ADDED = replace(FIX, id="a", quote="Repair malformed rows.", target="t2")
OTHER = replace(FIX, id="u", quote="Keep labels.", kind="unchanged")
FUNCTIONS = {"t1": "src/example.py:clean"}
SEED = {
    "claim_id": "k",
    "args": ["name"],
    "mutations": [{"path": "args[0]", "op": "space"}],
    "check": {"op": "no_error"},
}
COUNTER = {"claim_id": "k", "args": [""], "check": {"op": "no_error"}}


def pair(name, old, new):
    def result(value):
        return dict(stdout=value, exception=None, exit_code=0, timeout=False, message=None)

    return Pair(
        name,
        python_executable="python",
        python_version="3",
        **runner.summarize([result(old)] * 2, [result(new)] * 2),
    )


def test_extraction_separates_feature_cache_from_fix_cache(offline, review_context):
    text = "Add badges."
    feature = replace(FIX, quote=text)
    opts = offline({"claims": [asdict(feature)]}, {"claims": [], "non_behavior": ["s1"]})
    assert claims.extract(text, review_context, include_side_effects=True, **opts) == [feature]
    assert not claims.extract(text, review_context, **opts)
    assert not claims.extract(text, review_context, **opts)
    calls = opts["provider"].call_args_list
    assert [c.args[2]["messages"][0]["content"] for c in calls] == [
        model.prompt("claims"),
        model.prompt("fixes"),
    ]


@pytest.mark.parametrize("response", [[], [asdict(OTHER)]])
def test_no_correction_stops_before_generation_and_skips_labels(
    tmp_path, offline, simulated_checkout, monkeypatch, capsys, response
):
    folder = tmp_path / "revision"
    folder.mkdir()
    (folder / "meta.yaml").write_bytes(b"repo: repo\nparent: old\ncommit: new\n")
    (folder / "explanation.md").write_text(OTHER.quote, encoding="utf8")
    (folder / "verdict.yaml").write_bytes(b"\xff")
    fail = Mock(side_effect=AssertionError("not in scope"))
    monkeypatch.setattr(generate, "plan", fail)
    monkeypatch.setattr(runner, "run_pair", fail)
    opts = offline({"claims": response})
    for command in (["case", str(folder)], ["audit", ".", "old", "new", OTHER.quote]):
        assert cli.main(command, **opts) == 0
        row = json.loads(capsys.readouterr().out)
        assert row["status"] == "超出范围" and "没有修复承诺" in row["reason"]
        assert "score" not in row and not row["cards"]
        assert len(row["diagnostics"]["imports"]) == 2
    opts["provider"].assert_called_once()
    fail.assert_not_called()


def test_new_target_excluded_even_with_shared_caller(box, offline, monkeypatch):
    old = box.commit("def read(x): return x\n", "Before")
    new = box.commit("def read(x): return clean(x)\ndef clean(x): return x.strip()\n", "After")
    ctx = pipeline.context.collect(box.repo, old, new)
    helper = next(t for t in ctx.targets if t.function == "clean")
    assert helper.old is None
    opts = offline({"claims": [asdict(replace(FIX, target=helper.id))]})
    monkeypatch.setattr(runner, "run_pair", Mock(side_effect=AssertionError("unexpected run")))
    report = pipeline.audit(box.repo, old, new, FIX.quote, plan_only=True, **opts).as_dict()
    assert not report["claims"] and not report["plans"]
    assert report["status"] == "超出范围"
    (reason,) = report["excluded_claims"]
    assert reason["claim"]["quote"] == FIX.quote and reason["function"].endswith(":clean")
    assert reason["status"] == "超出范围" and reason["reason"] == "旧版没有该函数"
    log = pipeline.Diagnostics()
    assert not regression._recorded(report, {"parent": old, "commit": new}, FIX.quote, log)
    assert log.excluded_claims == [reason] and log.status == report["status"]
    opts["provider"].assert_called_once()
    assert box.worktrees().count(b"worktree ") == 1


def test_mixed_plan_is_restricted_through_generation_replay_and_scoring(
    tmp_path, offline, review_context, simulated_checkout, monkeypatch
):
    (target,) = review_context.targets
    added = replace(target, id="t2", function="clean_row", old=None)
    ctx = replace(review_context, targets=(target, added), replays=(Plan("t1", args=["ignored"]),))
    monkeypatch.setattr(pipeline.context, "collect", lambda *args: ctx)
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "meta.yaml").write_bytes(b"repo: repo\nparent: old\ncommit: new\n")
    text = " ".join(c.quote for c in (FIX, OTHER, ADDED))
    (folder / "explanation.md").write_text(text, encoding="utf8")
    (folder / "verdict.yaml").write_bytes(
        b"card_valid: true\nmismatches:\n- {probe: missed, kind: not_fixed}\n"
        b"- {probe: unrelated, kind: side_effect}\n"
    )
    opts = offline(
        {"claims": [asdict(c) for c in (FIX, OTHER, ADDED)]},
        {"plans": [SEED, COUNTER, {"target": "t1", "args": ["unrelated"]}]},
        {"bindings": []},
    )

    def run(repo, old, new, scripts, **kwargs):
        assert len(scripts) == 3
        return [pair(p.name, "1", "1") for p in scripts]

    monkeypatch.setattr(runner, "run_pair", run)
    report = regression.run_case(folder, plan_only=True, **opts).as_dict()
    assert report["scope"] == "fixes" and report["claims"] == [asdict(FIX)]
    assert [row["claim_id"] for row in report["plans"]] == ["k", "k"]
    assert [c["claim"]["id"] for c in report["excluded_claims"]] == ["a"]
    assert opts["provider"].call_count == 3
    messages = opts["provider"].call_args_list[1].args[2]["messages"]
    assert messages[0]["content"] == model.prompt("generate_fixes")
    payload = json.loads(messages[1]["content"])
    assert [t["id"] for t in payload["functions"]] == ["t1"]
    assert payload["claims"] == [asdict(FIX)]
    live = regression.run_case(folder, **opts)
    recorded = regression.run_case(folder, recorded=json.loads(json.dumps(report)))
    assert recorded.as_dict() == live.as_dict()
    assert live.diagnostics.comparable_count == 3 and live.diagnostics.status == "已检查无卡"
    assert live.score.misses == ("missed",)
    md = regression.Report([live]).markdown()
    assert "强卡召回 0 / 1" in md and "严格精度 —" in md
    assert "超出范围" in md and ADDED.quote in md
    with pytest.raises(ValueError, match="lacks ordinary inputs"):
        regression.run_case(folder, recorded=report, include_side_effects=True)


def test_in_scope_correction_without_runnable_probes_still_counts(
    tmp_path, offline, simulated_checkout
):
    opts = offline({"claims": [asdict(FIX)]}, {"plans": []})
    log = pipeline.Diagnostics()
    assert not pipeline.audit(tmp_path, "old", "new", FIX.quote, diagnostics=log, **opts)
    assert log.status == "未覆盖" and log.status not in pipeline.EXCLUDED
    assert any(i["stage"] == "coverage" for i in log.issues)


def test_dropped_quotes_do_not_exclude_a_case_from_recall(tmp_path, offline, simulated_checkout):
    opts = offline({"claims": [asdict(replace(FIX, quote="Invented phrase."))]})
    raw = pipeline.audit(tmp_path, "old", "new", FIX.quote, plan_only=True, **opts).as_dict()
    assert raw["status"] == "未覆盖" and "原句" in raw["reason"] and not raw["plans"]
    log = pipeline.Diagnostics()
    assert not regression._recorded(raw, {"parent": "old", "commit": "new"}, FIX.quote, log)
    assert log.status == "未覆盖" and log.status not in pipeline.EXCLUDED
    opts["provider"].assert_called_once()


def test_same_input_cannot_bypass_scope_via_prior_runs():
    trigger = Plan("t1", claim_id=FIX.id, check=Check("equals", "ok"))
    cases = [Probe(trigger, [a], {}) for a in ("first", "second")]
    results = [pair("good", "bad", "ok"), pair("bad", "bad", "bad")]
    ordinary = Probe(Plan("t1"), ["wide"], {})
    stale = replace(FIX, id="other", quote="New option.")
    past = recordings.Batch(
        [*cases, ordinary, Probe(replace(trigger, claim_id=stale.id), ["third"], {})],
        [*results, pair("unlinked", "1", "null"), pair("feature", "ok", "bad")],
        FUNCTIONS,
        [FIX, stale],
        (),
    )
    other = replace(past, functions={"t1": "src/new.py:clean"})
    log = pipeline.Diagnostics()
    (card,) = pipeline.review([], [], FUNCTIONS, [FIX], (), previous=[past, other], diagnostics=log)
    assert card.finding.kind == "not_fixed" and card.finding.evidence.name == "prior1-bad"
    assert log.comparable_count == 2
    assert [log.probe_sets[k]["retained"] for k in ("prior1", "prior2")] == [2, 0]
    assert len(past.probes) == 4


def test_even_a_linked_side_effect_requires_an_explicit_switch():
    plan = Plan("t1", claim_id="k", observe="stdout", check=Check("contains", "!"))
    probe = Probe(plan, ["emit", "start\nend"], {})
    data = pair("row", "start\nend", "! start")
    log = pipeline.Diagnostics()
    args = ([probe], [data], FUNCTIONS, [FIX], ())
    assert not pipeline.review(*args, diagnostics=log)
    assert log.status == "已检查无卡" and not log.candidates
    (card,) = pipeline.review(*args, include_side_effects=True)
    assert card.finding.kind == "side_effect"


def test_old_fix_label_cannot_silently_authorize_a_new_feature():
    saved = {
        "old": "old",
        "new": "new",
        "claims": [asdict(FIX)],
        "announced_fields": [],
        "plans": [],
    }
    with pytest.raises(ValueError, match="--include-plan"):
        regression._recorded(
            saved, {"parent": "old", "commit": "new"}, FIX.quote, pipeline.Diagnostics()
        )
    assert not regression._recorded(
        saved,
        {"parent": "old", "commit": "new"},
        FIX.quote,
        pipeline.Diagnostics(),
        include_side_effects=True,
    )
