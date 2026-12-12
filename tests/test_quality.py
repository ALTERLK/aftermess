"""Contract and evidence checks on invented inputs."""

import json
from dataclasses import replace

import pytest

from aftermess import cards, pipeline, runner
from aftermess.normalize import normalize
from aftermess.schema import Check, Claim, Pair, Plan, Probe


def observation(data):
    error = isinstance(data, BaseException)
    return dict(
        stdout="" if error else json.dumps(data),
        exception=type(data).__name__ if error else None,
        message=str(data) if error else None,
        exit_code=int(error),
        timeout=False,
    )


def sample(name, a, b):
    return Pair(
        name,
        python_executable="",
        python_version="",
        **runner.summarize([observation(a)] * 2, [observation(b)] * 2),
    )


def review(probes, rows, claims=()):
    log = pipeline.Diagnostics()
    chosen = pipeline.review(
        probes,
        rows,
        {q.plan.target: q.plan.target for q in probes},
        list(claims),
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    return chosen, log


def test_threshold_rejects_weak_backfill_and_keeps_an_observed_state_change():
    items = [
        Probe(Plan("f"), [1], {}),
        Probe(Plan("g", adapter="scenario", origin="state:write"), [{"op": "call"}] * 2, {}),
    ]
    chosen, log = review(items, [sample("a", 3, 4), sample("b", [2, 2], [2, 3])])
    assert [c.finding.priority for c in chosen] == [3]
    assert [(d["priority"], d["status"]) for d in log.candidates] == [
        (2, "低于出卡门槛"),
        (3, "出卡"),
    ]


@pytest.mark.parametrize(
    "kind,arg",
    [
        ("str", "x"),
        ("dict", {}),
        ("list", []),
        ("int", 1),
        ("NoneType", None),
        ("types.SimpleNamespace", "x"),
    ],
)
def test_cannot_assess_missing_builtin_or_stub_attributes(kind, arg):
    err = AttributeError(f"'{kind}' object has no attribute 'save'")
    chosen, log = review([Probe(Plan("f"), [arg], {})], [sample("a", err, err)])
    assert not chosen and not log.candidates
    assert log.as_dict()["unevaluable_count"] == 1


def test_different_type_misuses_are_not_compared_but_domain_objects_are():
    a = AttributeError("'list' object has no attribute 'run'")
    b = TypeError("string indices must be integers")
    assert not normalize(sample("a", a, b), None)
    domain = AttributeError("'Queue' object has no attribute 'run'")
    assert normalize(sample("b", domain, domain), None)


def test_empty_boundary_validation_and_invalid_command_cannot_fill_slots():
    bad = {
        "stderr": "usage: read file\nread: error: the following arguments are required: file",
        "exit_code": 2,
        "stdout": "",
    }
    qs = [
        Probe(Plan("f", origin="boundary:limit"), [""], {}),
        Probe(Plan("g", origin="boundary:limit"), [12], {}),
        Probe(Plan("h", env={"LIMIT": ""}, origin="boundary:limit"), [], {}),
        Probe(Plan("i", adapter="cli"), [], {}),
        Probe(Plan("j", origin="replay:unchanged:app.py"), [1, 2], {}),
    ]
    rows = [sample(k, 1, ValueError("invalid limit")) for k in "abc"]
    rows += [
        sample("d", bad, {"exit_code": 1, "stderr": "error", "stdout": ""}),
        sample("e", TypeError("too many positional arguments"), ValueError("syntax error")),
    ]
    chosen, log = review(qs, rows)
    assert [f.finding.evidence.name for f in chosen] == ["b"]
    assert all(x["priority"] < 3 for x in log.candidates if x["probe"] != "b")


@pytest.mark.parametrize(
    "before,after",
    [
        ("/tmp/tmpasdf4567/out.csv", "/tmp/tmpa_9zx614/out.csv"),
        (r"F:\Temp\tmpabcd1234\report", r"F:\Temp\tmpabcd4567\report"),
        ("/run/old-12a45bc8/p/lib", "/run/new-909za22b/p/lib"),
        ("<Some object at 0xFFabc>", "<Some object at 0x8888>"),
    ],
)
def test_generated_paths_and_addresses_are_normalized_not_destroyed(before, after):
    pair = sample("a", {"output": before}, {"output": after})
    p = normalize(pair, None)
    assert p.old == p.new and p.reasons and p.original == pair
    assert not review([Probe(Plan("f"), ["x"], {})], [pair])[1].candidates
    kept = normalize(sample("b", before + "/left", after + "/right"), None)
    assert kept.old != kept.new
    literal = normalize(sample("c", "error 0xf123", "error 0x0123"), None)
    assert not literal.reasons and literal.old != literal.new


def test_structured_equivalence_respects_types_and_does_not_promote_an_unproved_fix():
    a = sample("a", {"w": 0, "b": 2}, {"b": 2, "w": 0})
    b = sample("b", {"w": 0}, {"w": False})
    _, log = review([Probe(Plan("f"), ["q"], {})] * 2, [a, b])
    assert [c["probe"] for c in log.candidates] == ["b"]
    claim = Claim("a", "Always show the total.", "fix", "f", "any", "total")
    q = Probe(Plan("f", claim_id="a", check=Check("contains", "total")), ["total"], {})
    chosen, log = review([q], [a], [claim])
    assert not chosen and "独立成功对照" in log.candidates[0]["support"]


@pytest.mark.parametrize(
    "change", ["same", "json", "adapter", "entry", "check", "method", "env", "claim"]
)
def test_same_result_requires_an_independent_compatible_success(change):
    claim = Claim("a", "Active records are valid.", "fix", "f", "record", "ok")
    plan = Plan("f", claim_id="a", check=Check("equals", True))
    q = Probe(plan, ["save", "active"], {})
    control = Probe(plan, ["save", "valid"], {})
    variants = {
        "same": q,
        "json": replace(control, args=["save", '{"active":true}']),
        "adapter": replace(control, plan=replace(plan, adapter="public")),
        "entry": replace(control, plan=replace(plan, entry="public:impl.py:save")),
        "check": replace(control, plan=replace(plan, check=Check("contains", True))),
        "method": replace(control, args=["discard", "active"]),
        "env": replace(control, plan=replace(plan, env={"X": "other"})),
        "claim": replace(control, plan=replace(plan, claim_id="b")),
    }
    rows = [sample("a", False, False), sample("b", False, True)]
    claims = [claim, replace(claim, id="b")]
    chosen, log = review([q, variants[change]], rows, claims)
    assert not chosen and "独立成功对照" in log.candidates[0]["support"]
    chosen, _ = review([q, control], rows, claims)
    assert len(chosen) == 1 and chosen[0].finding.support.endswith("b")


def test_a_business_exception_needs_its_own_successful_control():
    claim = Claim("a", "All stores open.", "fix", "f", "stores", "open")
    p = Plan("f", claim_id="a", check=Check("no_error"))
    qs = [Probe(p, [x], {}) for x in ("north", "south")]
    err = LookupError("missing")
    rows = [sample("a", err, err), sample("b", err, True)]
    assert not review(qs[:1], rows[:1], [claim])[0]
    found, _ = review(qs, rows, [claim])
    assert found[0].finding.kind == "not_fixed"


def test_presentation_changes_are_last_and_limited_even_with_more_points():
    claims = [Claim(t, "Keep the notice.", "unchanged", t, "any", "notice") for t in "ab"]
    probes = [Probe(Plan(t, claim_id=t, observe="stdout"), ["page"], {}) for t in "ab"]
    probes.append(Probe(Plan("z", adapter="scenario", origin="state:clear"), [{"op": "call"}], {}))
    data = [
        sample("a", "Count: 3", "COUNT:  3"),
        sample("b", "│ mode │", "╔ mode ╗"),
        sample("z", [1], [2]),
    ]
    found, log = review(probes, data, claims)
    assert [c.finding.priority for c in found] == [3, 5]
    assert [c.finding.presentation for c in found] == [False, True]
    assert sum(row["status"] == "合并或排序未入选" for row in log.candidates) == 1
    assert cards.as_dict(found[0])["probe"] == "z"


@pytest.mark.parametrize(
    "error",
    [
        TypeError("'NoneType' object is not iterable"),
        AttributeError("'NoneType' object has no attribute 'items'"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_repeated_type_failures_have_a_real_control_or_remain_unevaluable(error, reverse):
    claim = Claim("a", "Accept None for the collection.", "fix", "f", "collection", "no crash")
    plan = Plan("f", claim_id="a", check=Check("no_error"))
    bad = Probe(plan, [None], {})
    good = Probe(plan, [["apple"]], {})
    failed = sample("failed", error, error)
    success = sample("accepted", 1, 1)
    probes, rows = [bad, good], [failed, success]
    if reverse:
        probes.reverse()
        rows.reverse()
    chosen, log = review(probes, rows, [claim])
    assert len(chosen) == 1 and chosen[0].finding.kind == "not_fixed"
    assert chosen[0].finding.evidence.name == "failed"
    assert chosen[0].finding.support.endswith("accepted")
    assert not log.unevaluable
    for other in (bad, replace(good, plan=replace(plan, env={"MODE": "other"}))):
        invalid, log = review([bad, other], [failed, success], [claim])
        assert not invalid and len(log.unevaluable) == 1
    invalid, log = review([bad], [failed], [claim])
    assert not invalid and log.unevaluable[0]["reason"] == "无法评估：调用类型不匹配"


def test_a_derived_variant_needs_its_own_evidence_of_a_repair():
    from aftermess.schema import Mutation

    c = Claim("k", "Handle absent collections.", "fix", "f", "items", "no crash")
    seed = Plan("f", claim_id="k", args=[None, "show"], check=Check("no_error"))
    err = TypeError("'NoneType' object is not iterable")
    rows = [sample("failed", err, err), sample("variation", None, None)]
    probes = [
        Probe(seed, [None, "show"], {}),
        Probe(seed, [None, "SHOW"], {}, Mutation("args[1]", "upper")),
    ]
    items, log = review(probes, rows, [c])
    assert not items and log.unevaluable[0]["probe"] == "failed"
    rows[1] = sample("variation", err, None)
    items, _ = review(probes, rows, [c])
    assert [item.finding.evidence.name for item in items] == ["failed"]


def test_no_control_can_make_a_call_binding_error_valid():
    claim = Claim("a", "Accept short input.", "fix", "f", "inputs", "no crash")
    plan = Plan("f", claim_id="a", check=Check("no_error"))
    e = TypeError("too many positional arguments")
    chosen, log = review(
        [Probe(plan, [n], {}) for n in [1, 2]],
        [sample("bad", e, e), sample("ok", False, True)],
        [claim],
    )
    assert not chosen and log.unevaluable[0]["reason"] == "无法评估：调用签名不匹配"


def test_a_control_that_failed_or_fluctuated_is_insufficient():
    claim = Claim("a", "Empty entries run.", "fix", "f", "items", "no crash")
    plan = Plan("f", claim_id="a", check=Check("no_error"))
    exc = TypeError("'NoneType' object is not iterable")
    failed = sample("failed", exc, exc)
    unstable = sample("flaky", 0, 1)
    unstable = replace(
        unstable, new=[observation(1), observation(3)], stable=False, observed="unstable"
    )
    for row in (unstable, sample("exception", 1, RuntimeError("interrupted"))):
        _, log = review([Probe(plan, [n], {}) for n in (None, 1)], [failed, row], [claim])
        assert log.unevaluable[0]["probe"] == "failed"


def test_fix_without_a_check_cannot_use_an_accidental_control():
    from aftermess import evidence
    from aftermess.schema import Finding

    c = Claim("a", "Keep empty rows.", "fix", "f", "rows", "no crash")
    probe = Probe(Plan("f", claim_id="a"), [], {})
    pair = sample("a", None, LookupError("row"))
    item = evidence.Review(probe, c, pair, Finding("not_fixed", probe, pair, c))
    assert evidence._fix(item, [item])[0] == 0


@pytest.mark.parametrize(
    "a,b,display",
    [
        ("Saved 3 files", "Error: 3 files not saved", False),
        ("Saved 3 files", "Saved 4 files", False),
        ("Saved 3 files", "│ SAVED  3 files │", True),
        ("Total -3", "Total 3", False),
        ({"message": "Ready"}, {"message": "Failed"}, False),
        ({"message": "Ready"}, {"message": "┌ READY ┐"}, True),
    ],
)
def test_presentation_must_preserve_words(a, b, display):
    from aftermess.quality import presentation_only

    q = Probe(Plan("f", observe="stdout"), [], {})
    assert presentation_only(q, sample("words", a, b)) is display


@pytest.mark.parametrize(
    "left,right",
    [
        (["sample"], [{"label": "x"}]),
        (["sample"], [None]),
        ([{"id": "x"}], [{"key": "x"}]),
        ([[{"id": None, "value": "x"}]], [[{"id": 1, "value": False}]]),
        (['{"value":1}'], ["text"]),
    ],
)
def test_wrong_argument_shape_does_not_establish_a_valid_call(left, right):
    c = Claim("k", "Accept additional formats.", "fix", "f", "values", "no crash")
    plan = Plan("f", claim_id="k", check=Check("no_error"))
    err = AttributeError("'str' object has no attribute 'label'")
    items, log = review(
        [Probe(plan, x, {}) for x in (left, right)],
        [sample("invalid", err, err), sample("valid", 1, 1)],
        [c],
    )
    assert not items and [r["probe"] for r in log.unevaluable] == ["invalid"]


def test_null_can_be_replaced_at_the_same_nested_position_only():
    from aftermess.quality import type_compatible

    plan = Plan("f")
    item = Probe(plan, [], {"config": {"optional": [None, 2]}})
    other = Probe(plan, [], {"config": {"optional": [{"name": "Alice"}, 3]}})
    assert type_compatible(item, other)
    assert not type_compatible(other, item)
    assert not type_compatible(item, Probe(plan, [], {"config": {"other": [1, 2]}}))


@pytest.mark.parametrize(
    "quote,check,expected",
    [
        ("A missing value is allowed.", Check("no_error"), True),
        ("Accept None as a missing list.", Check("equals", []), True),
        ("Preserve the header.", Check("equals", []), False),
    ],
)
def test_control_alone_does_not_link_a_type_error_to_a_promise(quote, check, expected):
    c = Claim("k", quote, "fix", "f", "input", "read")
    p = Plan("f", claim_id="k", check=check)
    err = TypeError("'NoneType' object is not iterable")
    items, log = review(
        [Probe(p, [x], {}) for x in (None, ["a"])],
        [sample("missing", err, err), sample("available", [], [])],
        [c],
    )
    assert bool(items) is expected
    assert not log.unevaluable
    if expected:
        assert cards.as_dict(items[0])["type_control"] == "available"
    else:
        entry = next(row for row in log.candidates if row["probe"] == "missing")
        assert entry["priority"] < 3 and entry["status"] == "低于出卡门槛"


@pytest.mark.parametrize(
    "arg,other,failure",
    [
        ("first", "second", AttributeError("'str' object has no attribute 'items'")),
        ([1], [2], AttributeError("'list' object has no attribute 'label'")),
        (1, 2, TypeError("'int' object is not iterable")),
        ({"x": 1}, {"x": 2}, AttributeError("'dict' object has no attribute 'title'")),
        ("first", "second", AttributeError("'NoneType' object has no attribute 'items'")),
    ],
)
def test_success_cannot_validate_an_invalid_type_or_an_unsupplied_null(arg, other, failure):
    c = Claim("k", "Handle missing items.", "fix", "f", "items", "accept")
    plan = Plan("f", claim_id="k", check=Check("no_error"))
    items, log = review(
        [Probe(plan, [x], {}) for x in (arg, other)],
        [sample("a", failure, failure), sample("b", failure, "ok")],
        [c],
    )
    assert not items and log.unevaluable[0]["reason"] == "无法评估：调用类型不匹配"
    assert not log.candidates


def test_null_attribute_error_under_a_no_error_promise_keeps_the_successful_control():
    c = Claim("k", "Allow None in the source field.", "fix", "f", "source", "accept")
    plan = Plan("f", claim_id="k", check=Check("no_error"))
    failure = AttributeError("'NoneType' object has no attribute 'items'")
    items, log = review(
        [Probe(plan, [], {"source": x}) for x in (None, {"a": 1})],
        [sample("a", failure, failure), sample("b", failure, "ok")],
        [c],
    )
    assert not log.unevaluable
    assert [(x.finding.kind, x.finding.evidence.name) for x in items] == [("not_fixed", "a")]
    assert cards.as_dict(items[0])["type_control"] == "b"


def test_input_shape_is_checked_outside_the_null_position():
    c = Claim("k", "Accept None in an entry.", "fix", "f", "entry", "accept")
    plan = Plan("f", claim_id="k", check=Check("no_error"))
    e = AttributeError("'NoneType' object has no attribute 'items'")
    items, log = review(
        [Probe(plan, [None, 2], {}), Probe(plan, [{}, "two"], {})],
        [sample("a", e, e), sample("b", 0, 1)],
        [c],
    )
    assert not items and log.unevaluable[0]["probe"] == "a"


@pytest.mark.parametrize(
    "arg,error",
    [
        ({"label": "blue"}, AttributeError("'dict' object has no attribute 'label'")),
        (5, TypeError("'int' object is not a context manager")),
        (None, TypeError("'NoneType' object is not iterable")),
    ],
)
@pytest.mark.parametrize("old_ok", [True, False])
def test_only_one_version_rejects_the_supplied_type(arg, error, old_ok):
    probe = Probe(Plan("f"), [arg], {})
    before, after = ("ok", error) if old_ok else (error, "ok")
    chosen, log = review([probe], [sample("a", before, after)])
    assert not log.unevaluable
    assert [(c["kind"], c["status"]) for c in log.candidates] == [("side_effect", "出卡")]
    assert [c.finding.kind for c in chosen] == ["side_effect"]


def test_public_response_can_report_a_new_failure_on_the_request_type():
    probe = Probe(
        Plan("f", adapter="http"), [{"method": "POST", "path": "/", "json": {"id": 7}}], {}
    )
    ok = {"status": 200, "body": "ok"}
    error = {
        "status": 500,
        "exception": "AttributeError",
        "message": "'dict' object has no attribute 'id'",
    }
    items, log = review(
        [probe, probe], [sample("changed", [ok], [error]), sample("same", [error], [error])]
    )
    assert [r["probe"] for r in log.unevaluable] == ["same"]
    assert [(c.finding.evidence.name, c.finding.kind) for c in items] == [
        ("changed", "side_effect")
    ]


def test_two_failures_must_name_the_same_supplied_type():
    probe = Probe(Plan("f", origin="replay:unchanged:app.py"), [], {"record": {"n": 2}})
    left = AttributeError("'dict' object has no attribute 'name'")
    same = TypeError("'dict' object is not callable")
    other = TypeError("'int' object is not iterable")
    internal = AttributeError("'list' object has no attribute 'name'")
    items, log = review(
        [probe] * 3,
        [
            sample("same", left, same),
            sample("other", left, other),
            sample("internal", internal, internal),
        ],
    )
    assert [r["probe"] for r in log.unevaluable] == ["same"]
    assert [c.finding.evidence.name for c in items] == ["other"]
