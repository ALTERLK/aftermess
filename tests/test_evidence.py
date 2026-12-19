"""The same input batch should support the same cards, regardless of labels."""

from dataclasses import replace

from aftermess import pipeline
from aftermess.schema import Check, Claim, Mutation, Pair, Plan, Probe


def result(name, a, b, exc=None):
    old = dict(stdout=a, exception=None, message=None, exit_code=0, timeout=False)
    new = {**old, "stdout": b, "exception": exc, "exit_code": int(bool(exc))}
    return Pair(name, [old] * 2, [new] * 2, True, "changed", False, "", "")


def test_a_stable_but_failed_fix_gets_a_control_and_an_already_passing_one_does_not():
    claim = Claim("k", "Independent items are accepted.", "fix", "x", "items", "accepted")
    seed = Plan("x", claim_id="k", args=["one"], check=Check("equals", "accepted"))
    probes = [Probe(seed, [x], {}) for x in ("one", "two", "three")]
    rows = [
        result("a", "bad", "accepted"),
        result("b", "bad", "bad"),
        result("c", "accepted", "accepted"),
    ]
    log = pipeline.Diagnostics()
    (card,) = pipeline.review(probes, rows, {"x": "a.py:accept"}, [claim], (), diagnostics=log)
    assert log.status == "有卡" and log.comparable_count == 3
    assert card.finding.evidence.name == "b" and card.finding.kind == "not_fixed"
    assert card.finding.support.endswith("a")
    assert [c["status"] for c in log.candidates] == ["出卡", "证据不足"]


def test_promised_indicator_does_not_hide_lost_details():
    c = Claim("a", "Show a warning symbol.", "fix", "f", "notice", "warning")
    marker = Plan("f", claim_id="a", observe="stdout", check=Check("contains", "!"))
    p = Probe(marker, ["notify", "line one\nline two"], {})
    (card,) = pipeline.review(
        [p],
        [result("warn", "line one\nline two", "! line one")],
        {"f": "m.py:write"},
        [c],
        (),
        include_side_effects=True,
    )
    assert card.finding.kind == "side_effect"
    assert "部分" in card.finding.cause


def test_low_quality_checks_stay_visible_in_diagnostics():
    c = Claim("x", "Keep identifiers.", "fix", "f", "items", "preserve")
    seed = Plan("f", claim_id="x", args=["x"], check=Check("equals", "x"))
    mutated = Probe(seed, ['"x"'], {}, Mutation("args[0]", "quote"))
    missing = Probe(replace(seed, check=Check("no_error")), ["y"], {})
    broken = result("b", "ready", "", "AttributeError")
    broken.new[0]["message"] = "'types.SimpleNamespace' object has no attribute 'thing'"
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [mutated, missing],
        [result("a", "wrong", "wrong"), broken],
        {"f": "m.py:read"},
        [c],
        (),
        diagnostics=log,
    )
    assert all(item["status"] == "证据不足" for item in log.candidates)
    assert len(log.candidates) == 2


def test_unrelated_ordinary_inputs_can_yield_three_independent_cards():
    items = [Probe(Plan(t), ["input"], {}) for t in "abc"]
    cards = pipeline.review(
        items,
        [result(t, "1", "null") for t in "abc"],
        {t: "m.py:" + t for t in "abc"},
        [],
        (),
        include_side_effects=True,
    )
    assert len(cards) == 3


def test_claim_coverage_is_specific_to_call_or_edit_not_the_whole_function():
    claim = Claim("k", "Prefix successful replies.", "fix", "f", "success", "prefix")
    seed = Plan("f", claim_id="k", check=Check("contains", "OK: "))
    items = [
        Probe(seed, ["a"], {}),
        Probe(Plan("f"), ["b"], {}),
        Probe(Plan("f"), ["c"], {}),
    ]
    rows = [
        result("a", "first", "OK: first"),
        result("b", "next", "OK: next"),
        result("c", "failed", "unknown"),
    ]
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        items, rows, {"f": "m.py:reply"}, [claim], (), diagnostics=log, include_side_effects=True
    )
    assert [(r["probe"], r["status"]) for r in log.candidates] == [
        ("b", "证据不足"),
        ("c", "低于出卡门槛"),
    ]


def test_two_failed_synthetic_calls_need_support_but_an_existing_call_is_evidence():
    pair = result("a", "", "", "LookupError")
    pair.old[0].update(exception="FileNotFoundError", exit_code=1)
    log = pipeline.Diagnostics()
    q = Probe(Plan("t"), [], {})
    assert not pipeline.review(
        [q], [pair], {"t": "m.py:load"}, [], (), diagnostics=log, include_side_effects=True
    )
    assert log.candidates[0]["kind"] == "side_effect"
    replay = Probe(Plan("t", origin="replay:unchanged:main.py:10"), [], {})
    assert pipeline.review([replay], [pair], {"t": "m.py:load"}, [], (), include_side_effects=True)


def test_a_sequence_alone_does_not_establish_stream_semantics():
    probe = Probe(Plan("t", adapter="sequence"), [{"args": ["aa"]}, {"args": ["b"]}], {})
    data = result("a", '["aa", "b"]', '["a", "ab"]')
    plain = pipeline.Diagnostics()
    assert not pipeline.review(
        [probe], [data], {"t": "m.py:process"}, [], (), diagnostics=plain, include_side_effects=True
    )
    assert plain.candidates[0]["status"] == "低于出卡门槛" and not plain.normalization
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [probe],
        [data],
        {"t": "m.py:Stream.feed"},
        [],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    assert log.normalization[0]["reasons"] == ["流式分块边界"]


def test_real_http_and_command_failures_are_not_successful_returns():
    from aftermess.compare import passes

    check = Check("no_error")
    pair = result("api", '{"status":200}', '{"status":503}')
    old, new = pair.old[0], pair.new[0]
    assert passes(check, old, old, "http")
    assert not passes(check, new, old, "http")
    assert passes(check, new, old, "direct")
    cmd = {**new, "stdout": '[{"exit_code":2,"stderr":"refused"}]'}
    assert not passes(check, cmd, old, "scenario")
    item = Probe(Plan("t", adapter="http"), [{"path": "/sample"}], {})
    (one,) = pipeline.review(
        [item], [pair], {"t": "app.py:route"}, [], (), include_side_effects=True
    )
    assert one.finding.priority > 0 and one.finding.kind == "side_effect"


def test_method_observation_requires_a_call_and_can_verify_unchanged_values():
    claim = Claim("k", "Forward the delay.", "fix", "x", "delay", "forwarded")
    plan = Plan(
        "x",
        adapter="http",
        claim_id="k",
        watch={"class": "Scheduler", "method": "start", "parameters": ["delay"]},
        check=Check("equals", [{"delay": 1}]),
    )
    item = Probe(plan, [{"json": {"delay": 1}}], {})
    missing = result("unreached", "[]", "[]")
    seen = result("observed", '[{"delay":5}]', '[{"delay":5}]')
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [item, item], [missing, seen], {"x": "api.py:save"}, [claim], (), diagnostics=log
    )
    assert [c["probe"] for c in log.candidates] == ["unreached", "observed"]
    assert all("独立成功对照" in c["support"] for c in log.candidates)


def test_same_resolved_error_is_not_an_extra_effect_at_its_public_caller():
    claim = Claim("k", "Accept surrounding whitespace.", "fix", "child", "names", "read")
    seed = Plan(
        "child", adapter="public", entry="public:mod.py:read", claim_id="k", check=Check("no_error")
    )
    probes = [
        Probe(seed, [" red "], {}),
        Probe(Plan("top"), [" red "], {}),
        Probe(Plan("top"), ["blue "], {}),
        Probe(Plan("top", env={"MODE": "other"}), [" red "], {}),
    ]
    samples = [
        result(name, "", color)
        for name, color in (
            ("seed", "red"),
            ("repeat", "red"),
            ("distinct", "blue"),
            ("mode", "red"),
        )
    ]
    for sample in samples:
        sample.old[0].update(exception="ValueError", exit_code=1)
    diagnostics = pipeline.Diagnostics()
    pipeline.review(
        probes,
        samples,
        {"child": "low.py:unpack", "top": "mod.py:read"},
        [claim],
        (),
        diagnostics=diagnostics,
        include_side_effects=True,
    )
    assert {r["probe"] for r in diagnostics.candidates if not r["priority"]} == {"repeat"}


def test_more_output_does_not_disprove_a_specific_invariant():
    claim = Claim(
        "n", "The identifier stays visible.", "unchanged", "t", "values", "keep identifier"
    )
    plan = Plan("t", claim_id="n", check=Check("contains", "red"))
    items = [Probe(plan, ["1"], {}), Probe(plan, ["2"], {})]
    log = pipeline.Diagnostics()
    cards = pipeline.review(
        items,
        [result("a", "red", "red blue"), result("b", "red", "blue")],
        {"t": "m.py:f"},
        [claim],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    assert [c.finding.evidence.name for c in cards] == ["b"]
    assert log.candidates[0]["priority"] == 0


def test_redirected_result_needs_evidence_for_the_entrys_contract():
    claim = Claim("k", "Decode optional records.", "fix", "t", "records", "decoded")
    plan = Plan(
        "t",
        adapter="public",
        origin="public:mod.py:show",
        entry="public:mod.py:show",
        claim_id="k",
        check=Check("equals", 17),
    )
    items = [
        Probe(plan, ["record"], {}),
        Probe(Plan("t", check=Check("equals", 17)), ["17"], {}),
        Probe(Plan("t", claim_id="k", check=Check("contains", "not specified")), ["abc"], {}),
    ]
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        items,
        [result("same", "done", "done"), result("improved", "0", "17"), result("other", "0", "0")],
        {"t": "m.py:decode"},
        [claim],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    assert len(log.candidates) == 3 and all(not c["priority"] for c in log.candidates)


def test_forwarding_needs_a_matched_control_and_actual_calls_on_both_sides():
    claim = Claim("c", "Forward pages.", "fix", "x", "pages", "forward")
    plan = Plan(
        "x",
        adapter="http",
        origin="forward:pages",
        claim_id="c",
        check=Check("contains", {"pages": 4}),
        watch={"class": "Printer", "method": "print", "parameters": ["pages"]},
    )
    probes = [
        Probe(p, [{"method": "POST", "path": "/jobs", "json": {"pages": 4, "job": i}}], {})
        for i, p in enumerate(
            [plan, plan, plan, replace(plan, stubs={"external": [{"return": "x"}]})]
        )
    ]
    missed = '[{"pages":2}]'
    log = pipeline.Diagnostics()
    cards = pipeline.review(
        probes,
        [
            result("control", missed, '[{"pages":4}]'),
            result("empty", missed, "[]"),
            result("missed", missed, missed),
            result("separate", missed, missed),
        ],
        {"x": "api.py:submit"},
        [claim],
        (),
        diagnostics=log,
    )
    assert [c.finding.evidence.name for c in cards] == ["missed"]
    assert {r["probe"] for r in log.candidates if not r["priority"]} == {"empty", "separate"}


def test_repeated_results_and_persisted_state_have_distinct_evidence():
    steps = [{"op": "call"}, {"op": "method"}] * 2
    probes = [
        Probe(Plan("x", adapter="scenario", origin="state:" + key), steps, {})
        for key in ("repeat", "options", "delete")
    ]
    rows = [
        result(name, "[1,1,1,1]", text)
        for name, text in (
            ("repeat", "[1,1,0,1]"),
            ("state", "[1,1,0,2]"),
            ("same_effect", "[1,1,2,1]"),
        )
    ]
    cards = pipeline.review(
        probes, rows, {"x": "event.py:write"}, [], (), include_side_effects=True
    )
    assert [c.finding.evidence.name for c in cards] == ["state", "repeat"]
