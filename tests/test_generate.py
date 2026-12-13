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
    plans = generate.plan([FIX], review_context, include_side_effects=True, **opts)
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
    plans = generate.plan([], ctx, include_side_effects=True, **opts)
    assert [p.target for p in plans] == ["t1", "t1", "t2", "t2", "t2"]
    assert all(p.claim_id is None for p in plans)
    with pytest.raises(ValueError, match="t2"):
        generate.plan(
            [],
            replace(ctx, targets=(t, replace(t, id="t2"))),
            include_side_effects=True,
            **offline({"plans": DAILY}),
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
    plans = generate.plan([replace(FIX, target="t2")], ctx, include_side_effects=True, **opts)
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
    plans = generate.plan([FIX], review_context, issues=issues, include_side_effects=True, **opts)
    assert len(plans) == 3
    seed = next(p for p in plans if p.claim_id == "k1")
    assert seed.args == invalid["args"] and not seed.mutations
    assert [x["stage"] for x in issues] == ["mutation", "coverage"]
    assert issues[0]["path"] == "args[1]" and "k1" in issues[1]["error"]
    assert generate.plan([FIX], review_context, include_side_effects=True, **opts) == plans
    with pytest.raises(ValueError, match="plans list"):
        generate.plan(
            [], review_context, issues=[], include_side_effects=True, **offline({"plans": {}})
        )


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
        generate.plan([FIX], review_context, include_side_effects=True, **offline({"plans": rows}))


def test_extra_variant_metadata_is_not_executed_or_used_as_a_default(offline, review_context):
    row = {
        **SEED,
        "mutations": [
            {"op": "upper", "path": "kwargs.absent"},
            {"op": "space", "path": "args[0]", "comment": "extra", "args": ["unrelated"]},
        ],
    }
    issues = []
    plans = generate.plan(
        [FIX], review_context, issues=issues, **offline({"plans": [row, COUNTER]})
    )
    seed = next(p for p in plans if p.mutations)
    assert [p.args for p in mutate.expand(seed)] == [["word"], [" word "]]
    assert len(issues) == 2 and all(i["stage"] == "mutation" for i in issues)
    assert issues[0]["fields"] == ["args", "comment"]
    assert issues[1]["path"] == "kwargs.absent"


def test_atomic_claims_split_dense_batches_without_losing_a_target(review_context, monkeypatch):
    monkeypatch.setattr(generate, "_CLAIMS_PER_BATCH", 2)
    (target,) = review_context.targets
    functions = (target, replace(target, id="t2"), replace(target, id="t3"))
    claims = [replace(FIX, id=f"k{n}") for n in range(5)]
    claims.append(replace(FIX, id="other", target="t2"))
    batches = list(generate._batches(functions, claims))
    assert all(len(items) <= 2 for _, items in batches)
    assert [c for _, items in batches for c in items] == claims
    assert {t.id for batch, _ in batches for t in batch} == {"t1", "t2", "t3"}
    assert all({c.target for c in items} <= {t.id for t in batch} for batch, items in batches)


def test_diagnostics_ignore_response_metadata_but_still_validate_each_plan(offline, review_context):
    payload = {
        "plans": [*DAILY, {"target": "missing", "args": []}],
        "kwargs": {"unexpected": "value"},
        "observe": "stdout",
        "comment": "text",
    }
    issues = []
    plans = generate.plan(
        [], review_context, issues=issues, include_side_effects=True, **offline(payload)
    )
    assert len(plans) == len(DAILY)
    assert all(not p.kwargs and p.observe == "return" for p in plans)
    assert [i["stage"] for i in issues] == ["envelope", "plan"]
    assert issues[0]["fields"] == ["comment", "kwargs", "observe"]
    with pytest.raises(ValueError):
        generate.plan([], review_context, include_side_effects=True, **offline(payload))


def test_forwarding_uses_arbitrary_quoted_fields_and_real_neighboring_requests():
    from aftermess.schema import Context, Definition, Plan, Resource, Service, Target

    public = Definition("api.py", 1, "", "def submit(body): return obj.process(width=body.width)")
    inner = Definition(
        "render.py", 1, "", "def process(self,width): return self.grid.resize(width=width or 9)"
    )
    methods = (
        Resource("Image", "render.py", "Image", "", {"process": "self, width: int"}),
        Resource("Grid", "grid.py", "Grid", "", {"resize": "self, width: int=9"}),
    )
    ctx = Context(
        "old",
        "new",
        "",
        (Target("a", "submit", public, public), Target("b", "Image.process", inner, inner)),
        resources=methods,
        services=(Service("api.Client", "chat"),),
        actions={"load": ("item",)},
    )
    fix = Claim("q", "Pass width through.", "fix", "a", "size", "forward")
    one = {"method": "POST", "path": "/submit", "json": {"width": 8, "renderer": "compact"}}
    two = {**one, "json": {**one["json"], "renderer": "full"}}
    seed = Plan("a", adapter="http", entry="http:api.py:app", args=[one, two])
    plans = list(generate.forwarding_variants(ctx, [fix], [seed]))
    assert [p.args for p in plans] == [[one], [two], [one], [two]]
    assert all(
        p.watch == {"class": "Grid", "method": "resize", "parameters": ["width"]}
        and p.check.value == {"width": 8}
        and p.claim_id == "q"
        for p in plans
    )
    assert not plans[0].stubs and len(plans[2].stubs["api.Client"]) == 2
    assert not list(generate.forwarding_variants(ctx, [replace(fix, quote="Pass height.")], [seed]))
    assert not list(generate.forwarding_variants(ctx, [fix], [replace(seed, args=[one, one])]))
    other = replace(methods[0], id="Other")
    assert not list(
        generate.forwarding_variants(replace(ctx, resources=(*methods, other)), [fix], [seed])
    )
