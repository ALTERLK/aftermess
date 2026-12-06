import pytest

from aftermess.schema import (
    Check,
    Claim,
    Mutation,
    parse_announced_fields,
    parse_claims,
    parse_plans,
)

ROW = {
    "id": "k1",
    "quote": "Handles two words.",
    "kind": "fix",
    "target": "t1",
    "scope": "step names",
    "property": "the full name is retained",
}


def test_claims_require_source_quotes_and_keep_declared_fields_separate():
    unchanged = {**ROW, "id": "k2", "kind": "unchanged", "quote": "Case stays unchanged."}
    data = {"claims": [ROW, unchanged], "announced_fields": ["metadata.name"]}
    explanation = "Handles two words. Case stays unchanged."
    assert parse_claims(data, explanation=explanation, targets={"t1"}) == [
        Claim(**ROW),
        Claim(**unchanged),
    ]
    assert parse_announced_fields(data) == ("metadata.name",)
    assert parse_claims({"claims": []}) == []
    assert parse_announced_fields({"claims": []}) == ()


@pytest.mark.parametrize(
    "data",
    [
        {"claims": [ROW, ROW]},
        {"claims": [{**ROW, "kind": "unclear"}]},
        {"claims": [{**ROW, "quote": "handles two words."}]},
        {"claims": [{**ROW, "target": "t3"}]},
        {"claims": [{**ROW, "scope": " "}]},
        {"claims": [ROW], "announced_fields": "name"},
        {"claims": [ROW], "announced_fields": [False]},
        {"claims": [{}]},
        {"claims": {}},
        {"claims": [], "extra": None},
    ],
)
def test_rejects_unbound_or_malformed_claims(data):
    with pytest.raises(ValueError):
        parse_claims(data, explanation=ROW["quote"], targets={"t1"})


def test_parses_plans_with_and_without_claims():
    raw = {
        "claim_id": "k1",
        "adapter": "direct",
        "args": ["load sample"],
        "kwargs": {"options": [{"name": "slot"}]},
        "observe": "return",
        "mutations": [{"op": "quote", "path": "kwargs.options[0].name"}],
        "check": {"op": "contains", "value": "load sample"},
    }
    ordinary = {"target": "t2", "adapter": "sequence", "args": ["sample"]}
    linked, regular = parse_plans(
        {"plans": [raw, ordinary]}, claims=[Claim(**ROW)], targets={"t1", "t2"}
    )
    raw["kwargs"]["options"][0].clear()
    assert linked.target == "t1" and linked.claim_id == "k1"
    assert linked.check == Check("contains", "load sample")
    assert linked.mutations == (Mutation("kwargs.options[0].name", "quote"),)
    assert linked.mutations[0].parts() == ("kwargs", "options", 0, "name")
    assert linked.kwargs == {"options": [{"name": "slot"}]}
    assert regular.target == "t2" and regular.claim_id is None and regular.check is None
    assert regular.adapter == "sequence"
    assert parse_plans({"plans": [ordinary]}, claims=[]) == [regular]
    explicit = {**ordinary, "check": None, "claim_id": None}
    assert parse_plans({"plans": [explicit]}, claims=[]) == [regular]


@pytest.mark.parametrize(
    "update",
    [
        {"claim_id": "missing"},
        {"target": "other"},
        {"adapter": "shell"},
        {"script": "pass"},
        {"args": {}},
        {"kwargs": []},
        {"observe": "exec"},
        {"args": [float("nan")]},
        {"kwargs": {1: "key"}},
        {"args": [object()]},
        {"mutations": [{"path": "args[-1]", "op": "nest"}]},
        {"mutations": [{"path": "args[0].call()", "op": "space"}]},
        {"mutations": [{"path": "args[0]", "op": "unknown"}]},
        {"check": {"op": "no_error", "value": 3}},
        {"check": {"op": "equals"}},
        {"check": {"op": "exec"}},
        {"check": None},
    ],
)
def test_rejects_invalid_plans(update):
    plan = {"claim_id": "k1", "check": {"op": "no_error"}, **update}
    with pytest.raises(ValueError):
        parse_plans({"plans": [plan]}, claims=[Claim(**ROW)], targets={"t1", "other"})


def test_ordinary_plan_needs_a_valid_target_even_without_claims():
    for row in ({}, {"target": "unknown"}):
        with pytest.raises(ValueError):
            parse_plans({"plans": [row]}, targets={"t1"})
