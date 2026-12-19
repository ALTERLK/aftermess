"""Combine saved observations only for the same revisions and concrete calls."""

import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from aftermess import __main__ as cli
from aftermess import cards, pipeline, recordings, regression, runner
from aftermess.schema import Check, Claim, Finding, Pair, Plan, Probe


def pair(index, a="1", b="2"):
    old = dict(stdout=a, exception=None, message=None, exit_code=0, timeout=False)
    new = {**old, "stdout": b}
    return Pair(
        f"p{index:03d}.py",
        python_executable="local",
        python_version="3.12",
        **runner.summarize([old] * 2, [new] * 2),
    )


def sample(*inputs, target="t1", function="clean", claim=None):
    rows = []
    for i, arg in enumerate(inputs, 1):
        plan = Plan(
            target,
            claim_id=claim.id if claim else None,
            args=[arg],
            check=Check("equals", 2) if claim else None,
        )
        rows.append(
            {
                **asdict(plan),
                "function": function,
                "file": "src/example.py",
                "probes": [dict(args=[arg], kwargs={}, mutation=None, result=asdict(pair(i)))],
            }
        )
    return dict(
        old="old",
        new="new",
        claims=[asdict(claim)] if claim else [],
        announced_fields=[],
        plans=rows,
        issues=[],
    )


def test_union_keeps_old_batch_and_rebinds_ids_without_merging_different_targets():
    c = Claim("first", "Trim.", "fix", "t1", "text", "trim")
    earlier = sample("a", "b", claim=c)
    newer = sample("b", "c", target="other", claim=replace(c, id="second", target="other"))
    third = sample("b", target="t1", function="format", claim=replace(c, quote="Format."))
    batches, _ = recordings.previous([earlier, newer, third], "old", "new", "Trim. Format.")
    stats = {}
    union = recordings.combine(batches[:2], batches[2], stats)
    assert [q.args for q in union.probes] == [["a"], ["b"], ["c"], ["b"]]
    assert len({p.name for p in union.pairs}) == 4 and len(union.claims) == 2
    assert [c.quote for c in union.claims] == ["Trim.", "Format."]
    for q in union.probes:
        (matched,) = [c for c in union.claims if c.id == q.plan.claim_id]
        assert q.plan.target == matched.target
    assert stats["prior1"] == {"retained": 2, "overlap": 0}
    assert stats["prior2"] == {"retained": 1, "overlap": 1}
    assert union.functions[union.probes[-1].plan.target] == "src/example.py:format"
    assert earlier == sample("a", "b", claim=c)


def test_imported_data_never_turns_into_an_executable_call(
    tmp_path, monkeypatch, offline, simulated_checkout
):
    earlier = sample("retained")
    earlier["plans"][0]["adapter"] = "mock"
    history = tmp_path / "before.json"
    history.write_text(json.dumps(earlier), encoding="utf8")
    run = Mock(return_value=[pair(1), pair(2)])
    monkeypatch.setattr(pipeline.runner, "run_pair", run)
    opts = offline(
        {"claims": []}, {"plans": [{"target": "t1", "args": [a]} for a in ("new", "other")]}
    )
    report = pipeline.audit(
        tmp_path,
        "old",
        "new",
        "text",
        include_plans=(history,),
        plan_only=True,
        include_side_effects=True,
        **opts,
    )
    assert len(run.call_args.args[3]) == 2
    log = pipeline.Diagnostics()
    regression._recorded(
        report.as_dict(), {"parent": "old", "commit": "new"}, "text", log, include_side_effects=True
    )
    assert log.probe_sets["prior1"]["retained"] == 1 and log.probe_sets["current"]["retained"] == 2


def test_live_run_executes_only_new_calls_and_offline_run_verifies_reused_inputs(
    monkeypatch, tmp_path, offline, simulated_checkout
):
    earlier = sample("a", target="old-target")
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(earlier), encoding="utf8")
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [a]} for a in ("a", "b")]})

    def run(repo, old, new, paths, **kw):
        (one,) = paths
        assert '"b"' in one.read_text(encoding="utf8")
        return [pair(1)]

    monkeypatch.setattr(pipeline.runner, "run_pair", run)
    report = pipeline.audit(
        tmp_path,
        "old",
        "new",
        "text",
        include_plans=(path,),
        plan_only=True,
        include_side_effects=True,
        **opts,
    )
    raw = json.loads(json.dumps(report.as_dict()))
    meta = {"parent": "old", "commit": "new"}
    d = pipeline.Diagnostics()
    regression._recorded(raw, meta, "text", d, include_side_effects=True)
    assert d.probe_sets["current"] == {"retained": 1, "overlap": 1}
    assert d.probe_sets["prior1"]["retained"] == 1
    assert raw["plans"][0]["probes"] == [] and raw["issues"][0]["stage"] == "included"
    raw["included"].clear()
    with pytest.raises(ValueError, match="Incomplete"):
        regression._recorded(raw, meta, "text", pipeline.Diagnostics(), include_side_effects=True)


def test_prior_cannot_cross_revisions_quotes_or_ambiguous_cases(tmp_path):
    path = tmp_path / "batch.json"
    raw = sample("a", claim=Claim("k", "Trim.", "fix", "t1", "all", "clean"))
    path.write_text(json.dumps({"cases": [dict(raw, id="one")] * 2}), encoding="utf8")
    assert recordings.select((path,), "old", "new", "unseen") == []
    with pytest.raises(ValueError, match="single"):
        recordings.select((path,), "old", "new", "one")
    with pytest.raises(ValueError, match="Quote"):
        recordings.read(raw, "old", "new", "other")
    path.write_text(json.dumps(raw), encoding="utf8")
    with pytest.raises(ValueError, match="revisions"):
        recordings.select((path,), "other", "new")
    raw["plans"][0]["probes"][0]["result"]["old"].pop()
    with pytest.raises(ValueError, match="repetition"):
        recordings.read(raw, "old", "new", "Trim.")


def test_offline_cli_can_add_history_without_a_provider_or_checkout(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "example"
    folder.mkdir()
    (folder / "meta.yaml").write_text("repo: nowhere\nparent: old\ncommit: new\n", encoding="utf8")
    (folder / "explanation.md").write_text("Example.", encoding="utf8")

    def archive(name, inputs):
        path = tmp_path / name
        path.write_text(
            json.dumps({"cases": [dict(sample(*inputs), id=folder.name)]}), encoding="utf8"
        )
        return str(path)

    cmd = [
        "regression",
        "--include-side-effects",
        str(tmp_path),
        "--case",
        "example",
        "--from-plan",
        archive("now.json", ["b", "c"]),
        "--include-plan",
        archive("previous.json", ["a", "b"]),
    ]
    monkeypatch.setattr(pipeline, "audit", Mock(side_effect=AssertionError))
    monkeypatch.setattr(pipeline.model, "local_settings", Mock(side_effect=AssertionError))
    assert cli.main(cmd) == 0
    row = json.loads(capsys.readouterr().out)["cases"][0]
    stats = row["diagnostics"]["probe_sets"]
    assert stats == {
        "prior1": {"retained": 2, "overlap": 0},
        "current": {"retained": 1, "overlap": 1},
    }


def candidate(key, args, *, linked=True, fails=False, score=4):
    claim = Claim("same", "Keep values.", "unchanged", "op", "values", "keep") if linked else None
    probe = Probe(Plan("op", claim_id="same" if linked else None), args, {})
    evidence = replace(pair(1), name=key)
    if fails:
        for run in evidence.old + evidence.new:
            run.update(exit_code=1, exception="ValueError")
    return Finding("side_effect", probe, evidence, claim, "same", priority=score, group=("effect",))


@pytest.mark.parametrize(
    "less,better",
    [
        (candidate("short", ["x"], linked=False), candidate("claim", ["a longer input"])),
        (candidate("short", ["x"], fails=True), candidate("normal", ["more detail"])),
        (candidate("short", [""]), candidate("valid", ["more detail"])),
        (candidate("short", []), candidate("zero", [0])),
    ],
)
def test_equal_strength_prefers_linked_normal_nonempty_evidence(less, better):
    assert cards.select([less, better])[0].finding == better


def test_named_calls_keep_distinct_slots_for_one_promise():
    a = candidate("up", ["publish", "record"])
    b = candidate("down", ["remove", "record"])
    c = candidate("copy", ["publish", "other record"])
    assert {card.finding.evidence.name for card in cards.select([c, b, a])} == {"up", "down"}
