import json
from dataclasses import replace

import pytest

from aftermess import generate, mutate
from aftermess.schema import Claim

FIX = Claim("k1", "Spaces go.", "fix", "t1", "words", "trim")
DAILY = [{"target": "t1", "args": [s]} for s in ("a", " b ")]
SEED = {
    "claim_id": "k1",
    "args": ["word"],
    "mutations": [{"op": "space", "path": "args[0]"}],
    "check": {"op": "equals", "value": "word"},
}
COUNTER = {"claim_id": "k1", "args": [""], "check": {"op": "no_error"}}


def test_generation_uses_evidence_and_local_mutations(offline, review_context):
    opts = offline({"plans": [SEED, COUNTER, *DAILY]})
    plans = generate.plan([FIX], review_context, **opts)
    assert [p.target for p in plans] == ["t1"] * 4
    assert [p.claim_id for p in plans] == ["k1", "k1", None, None]
    assert [q.args[0] for p in plans for q in mutate.expand(p)] == [
        "word",
        " word ",
        "",
        "a",
        " b ",
    ]
    opts["provider"].assert_called_once()
    data = json.loads(opts["provider"].call_args.args[2]["messages"][1]["content"])
    assert data["claims"][0]["quote"] == FIX.quote
    (fn,) = data["functions"]
    assert fn["call_sites"][0]["expression"] == "clean('a')"
    assert fn["tests"][0]["file"] == "tests/test_clean.py"
    assert "strip" in fn["new_source"] and "strip" not in fn["old_source"]
    assert "unrelated patch" not in str(data)


def test_each_target_gets_ordinary_examples_without_any_claim(offline, review_context):
    (t,) = review_context.targets
    ctx = replace(review_context, targets=(t, replace(t, id="t2", call_sites=(), tests=())))
    opts = offline({"plans": [*DAILY, *[{"target": "t2", "args": [i]} for i in (1, 2, 3)]]})
    plans = generate.plan([], ctx, **opts)
    assert [p.target for p in plans] == ["t1", "t1", "t2", "t2", "t2"]
    assert all(p.claim_id is None for p in plans)
    with pytest.raises(ValueError, match="t2"):
        generate.plan(
            [], replace(ctx, targets=(t, replace(t, id="t2"))), **offline({"plans": DAILY})
        )


def test_batches_keep_target_ids_and_only_receive_their_own_claims(
    offline, review_context, monkeypatch
):
    monkeypatch.setattr(generate, "_BATCH_SIZE", 1)
    (t,) = review_context.targets
    ctx = replace(review_context, targets=(t, replace(t, id="t2")))
    opts = offline(
        {"plans": DAILY},
        {"plans": [SEED, COUNTER, *[{**item, "target": "t2"} for item in DAILY]]},
    )
    plans = generate.plan([replace(FIX, target="t2")], ctx, **opts)
    assert [p.target for p in plans] == ["t1"] * 2 + ["t2"] * 4
    first, second = [
        json.loads(call.args[2]["messages"][1]["content"])
        for call in opts["provider"].call_args_list
    ]
    assert first["claims"] == [] and first["functions"][0]["id"] == "t1"
    assert second["claims"][0]["target"] == second["functions"][0]["id"] == "t2"
    with pytest.raises(ValueError, match="Unknown target: absent"):
        generate.plan([replace(FIX, target="absent")], ctx, **opts)
    assert opts["provider"].call_count == 2


def test_diagnostics_surface_missing_coverage_but_do_not_accept_invalid_envelopes(
    offline, review_context
):
    issues = []
    invalid = {**SEED, "mutations": [{"path": "args[1]", "op": "upper"}]}
    opts = offline({"plans": [invalid, *DAILY]})
    plans = generate.plan([FIX], review_context, issues=issues, **opts)
    assert len(plans) == 2
    assert [x["stage"] for x in issues] == ["plan", "coverage"]
    assert issues[0]["plan"] == invalid and "k1" in issues[1]["error"]
    with pytest.raises(ValueError, match="plans list"):
        generate.plan([], review_context, issues=[], **offline({"plans": {}}))


@pytest.mark.parametrize(
    "rows",
    [
        [SEED, COUNTER],
        [SEED, *DAILY],
        [COUNTER, *DAILY],
        [SEED, SEED, COUNTER, *DAILY],
        [SEED, COUNTER, *DAILY, DAILY[0]],
        [SEED, COUNTER, *DAILY, {"target": "t1", "args": [1]}, {"target": "t1", "args": [2]}],
        [SEED, {**COUNTER, "args": [" word "]}, *DAILY],
        [SEED, COUNTER, *DAILY, {"target": "t1", "check": {"op": "unchanged"}}],
        [{**SEED, "mutations": [{"op": "lower", "path": "args[0]"}]}, COUNTER, *DAILY],
        [{**SEED, "code": "not data"}, COUNTER, *DAILY],
    ],
)
def test_invalid_or_incomplete_plans_fail_before_execution(rows, offline, review_context):
    with pytest.raises(ValueError):
        generate.plan([FIX], review_context, **offline({"plans": rows}))
