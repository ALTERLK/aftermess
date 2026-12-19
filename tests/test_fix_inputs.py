"""A local example must check a specific correction before entering the default review."""

import json
from dataclasses import asdict, replace

import pytest

from aftermess import fix_inputs, generate, model, replay, scenarios
from aftermess.schema import Boundary, Check, Claim, Plan

FIX = Claim("k", "Repair nested rows.", "fix", "t1", "nested rows", "return a record")
CHECK = {"op": "contains", "value": "row"}


def link(index, claim="k", check=None):
    return {"input": f"i{index}", "claim_id": claim, "check": check or CHECK}


def sent(opts):
    messages = opts["provider"].call_args.args[2]["messages"]
    assert messages[0]["content"] == model.prompt("bind_fixes")
    return json.loads(messages[1]["content"])


def test_only_supported_replays_and_nested_examples_are_kept(offline, review_context):
    example = Plan("t1", args=['["row"]'], origin="replay:old:m.py:5")
    ctx = replace(review_context, replays=(example, example, replace(example, args=["skip"])))
    opts = offline({"plans": []}, {"bindings": [link(1), link(3)]})
    plans = generate.plan([FIX], ctx, issues=[], **opts)
    assert [p.args for p in plans] == [['["row"]'], ['[["row"]]']]
    assert [p.origin for p in plans] == [example.origin, "container:" + example.origin]
    assert all(p.claim_id == "k" and p.check == Check("contains", "row") for p in plans)
    payload = sent(opts)
    assert payload["claims"] == [asdict(FIX)] and len(payload["inputs"]) == 4
    assert generate.plan([FIX], ctx, issues=[], **opts) == plans
    assert opts["provider"].call_count == 2
    assert example.claim_id is None and example.check is None


def test_boundary_keeps_other_arguments_but_needs_its_own_check(offline, review_context):
    ctx = replace(review_context, boundaries=(Boundary("t1", "x", 300, 1, length=True),))
    claim = replace(FIX, quote="Repair long labels.", scope="long labels", property="no crash")
    seed = {"claim_id": "k", "args": ["x"], "receiver": {"args": [7]}, "check": CHECK}
    opts = offline({"plans": [seed]}, {"bindings": [link(2, check={"op": "no_error"})]})
    varied, original = generate.plan([claim], ctx, issues=[], **opts)
    inputs = sent(opts)["inputs"]
    assert [v["args"][0]["length"] for v in inputs.values()] == [300, 301, 600]
    assert all(v["receiver"] == {"args": [7]} for v in inputs.values())
    assert varied.origin.startswith("boundary:") and varied.args == ["x" * 301]
    assert varied.claim_id == "k" and varied.check == Check("no_error")
    assert original.check == Check("contains", "row")


def test_legacy_and_stateful_inputs_are_matched_individually(monkeypatch, offline, review_context):
    def local(name):
        return Plan("t1", args=[name], origin=name)

    monkeypatch.setattr(
        replay, "legacy", lambda ctx, plans=None: [] if plans else [local("legacy")]
    )
    monkeypatch.setattr(replay, "recover", lambda *_: [local("adapted")])
    monkeypatch.setattr(scenarios, "file_variants", lambda *_: [local("repeat"), local("delete")])
    seed = {"claim_id": "k", "args": ["record"], "check": CHECK}
    opts = offline({"plans": [seed]}, {"bindings": [link(1), link(2), link(4)]})
    plans = generate.plan([FIX], review_context, issues=[], **opts)
    assert [p.origin for p in plans] == ["legacy", "adapted", "delete", ""]
    assert all(p.claim_id == FIX.id and p.check for p in plans)


def test_other_targets_unrelated_claims_and_edited_inputs_are_rejected(offline, review_context):
    t = review_context.targets[0]
    ctx = replace(review_context, targets=(t, replace(t, id="u"), replace(t, id="n", old=None)))
    claims = [
        FIX,
        replace(FIX, id="a", target="u"),
        replace(FIX, id="b", target="n"),
        replace(FIX, id="c", kind="unchanged"),
    ]
    rows = [link(1, s) for s in ("a", "b", "c", None)]
    rows.extend([link(2), {**link(1), "args": ["other"]}, link(1, check={"op": "unchanged"})])
    opts = offline({"bindings": rows})
    issues = []
    examples = [Plan("t1", args=["one"]), Plan("n", args=["two"])]
    assert not list(fix_inputs.bind(ctx, claims, examples, issues=issues, **opts))
    assert sent(opts)["claims"] == [asdict(FIX)]
    assert len(issues) == len(rows) and all(i["stage"] == "binding" for i in issues)
    opts["provider"].assert_called_once()


def test_no_eligible_examples_never_request_binding(offline, review_context):
    opts = offline()
    examples = [Plan("other"), Plan("t1", claim_id="k", check=Check("no_error"))]
    assert not list(fix_inputs.bind(review_context, [FIX], examples, issues=None, **opts))
    opts["provider"].assert_not_called()


def test_batches_do_not_accept_ids_from_earlier_requests(offline, review_context):
    examples = [Plan("t1", args=[i]) for i in range(25)]
    opts = offline({"bindings": [link(1)]}, {"bindings": [link(1), link(25)]})
    issues = []
    kept = list(fix_inputs.bind(review_context, [FIX], examples, issues=issues, **opts))
    assert [p.args for p in kept] == [[0], [24]]
    assert len(issues) == 1 and opts["provider"].call_count == 2


def test_unrecognized_response_never_promotes_unlinked_inputs(offline, review_context):
    opts = offline({"plans": []})
    args = (review_context, [FIX], [Plan("t1")])
    with pytest.raises(ValueError, match="input bindings"):
        list(fix_inputs.bind(*args, issues=None, **opts))
    issues = []
    assert not list(fix_inputs.bind(*args, issues=issues, **opts))
    assert issues[0]["stage"] == "binding"
