import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aftermess import budget, model
from aftermess.verification import decision, planning, requests, source

QUOTE = "Restore single-line labels."
SCENE = {"file": "label.py", "scenario": "a name", "input": "Alice", "expected": "one line"}


def claim(quote, n=0):
    return {
        "quote": quote,
        "core": SCENE,
        "gaps": [
            {
                **SCENE,
                "scenario": f"gap {i}",
                "input": "A" + "\n" * (i + 1) + "lice",
                "cue": quote,
                "dimension": "line breaks",
            }
            for i in range(n)
        ],
    }


def test_cores_first_limits_and_verbatim_quotes():
    issues = []
    parts = [QUOTE, "Preserve accents."]
    items = planning.hypotheses(
        {"claims": [claim(parts[0], 9), claim("A paraphrase"), claim(parts[1], 3)]},
        " ".join(parts),
        {"label.py"},
        issues,
    )
    assert len(items) == 6
    assert [item["quote"] for item in items[:2]] == parts
    assert [item["kind"] for item in items] == ["core", "core"] + ["gap"] * 4
    assert [i["stage"] for i in issues] == ["quote", "limit"]
    assert len(planning.hypotheses({"claims": [claim(QUOTE, 7)]}, QUOTE, {"label.py"}, [])) == 5
    with pytest.raises(ValueError, match="核心"):
        planning.hypotheses({"claims": [claim(QUOTE)]}, QUOTE, set(), [])


def test_gap_requires_a_verbatim_cue_and_contrasting_concrete_input():
    plan = claim(QUOTE, 1)
    first = plan["gaps"][0]
    plan["gaps"] = [
        {**first, "input": SCENE["input"], "scenario": "a different description"},
        {**first, "cue": "unrelated phrase"},
        first,
        {**first, "scenario": "same example repeated"},
    ]
    issues = []
    core, gap = planning.hypotheses({"claims": [plan]}, QUOTE, {"label.py"}, issues)
    assert gap["core_input"] == core["input"] == "Alice"
    assert gap["input"] == "A\nlice" and gap["dimension"] == "line breaks"
    assert [i["gap"] for i in issues] == [1, 2]


def parse(body, protected=(), **kw):
    return planning.parse_test(
        {"source": "def test_label():\n" + body, **kw},
        {"quote": QUOTE, "id": "p001"},
        "spec",
        protected,
    )


def test_every_assertion_needs_a_real_comment():
    valid = f"    assert label('x')  # {QUOTE}\n"
    assert parse(valid).node == "spec/test_aftermess_p001.py::test_label"
    with pytest.raises(ValueError, match="说明原句"):
        parse(valid + "\n    assert label('y')\n")
    with pytest.raises(ValueError, match="说明原句"):
        parse(f"    assert label('x'), '# {QUOTE}'\n")
    with pytest.raises(ValueError, match="实际行为"):
        parse(f"    assert 2 == 3  # {QUOTE}\n")
    with pytest.raises(ValueError, match="替身"):
        parse("    monkeypatch.setitem(sys.modules, 'pkg', substitute)\n" + valid, {"pkg.run"})
    with pytest.raises(ValueError, match="替身"):
        parse(valid, stubs=["../pkg"])


@pytest.mark.parametrize(
    "body",
    [
        "from unittest.mock import patch as stub\n    stub('service.read')",
        "monkeypatch.setattr(service, 'read', lambda: 0)",
        "monkeypatch.setattr('service.read', lambda: 0)",
        "service.read = lambda: 0",
        "mocker.patch('service.Reader')",
        "import service as s\n    patch.object(s, 'read')",
        "from service import Reader as R\n    r = R()\n    r.load = lambda: 1",
        "patch.dict('sys.modules', {'service': other})",
        "mocker.patch.multiple(service, read=replacement)",
    ],
)
def test_internal_substitution_is_rejected(body):
    with pytest.raises(ValueError, match="被改实现"):
        parse(
            f"    {body}\n    assert service.read()  # {QUOTE}\n",
            {"service.read", "service.Reader", "service.Reader.load"},
        )


def test_peripheral_substitutes_are_recorded_even_when_available():
    test = parse(
        f"""    from unittest.mock import Mock
    class Display: pass
    monkeypatch.setitem(sys.modules, 'missing_terminal', Display())
    monkeypatch.setattr(service, 'screen', Display())
    service.client = Mock()
    assert service.read()  # {QUOTE}
""",
        {"service", "service.read"},
        stubs=["missing_terminal"],
    )
    assert test.stubs == ("missing_terminal", "service.client", "service.screen")
    with pytest.raises(ValueError, match="观测"):
        parse(f"    sys.settrace(None)\n    assert label(1)  # {QUOTE}\n")


def test_repeating_a_call_is_not_replacing_its_implementation():
    code = f"""    from service import read
    value = read()
    value = read()
    assert value  # {QUOTE}
"""
    assert not parse(code, {"service.read"}).stubs
    with pytest.raises(ValueError, match="被改实现"):
        parse(code.replace("value = read()", "read = lambda: 1"), {"service.read"})


@pytest.mark.parametrize(
    ("name", "section"),
    [
        ("pyproject.toml", "tool.pytest.ini_options"),
        ("tox.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
    ],
)
def test_native_config_uses_only_the_checkout(tmp_path, name, section):
    tree = tmp_path / "copy"
    tree.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    assert source.configuration(tree) == ""
    (tree / "pyproject.toml").write_text("[build-system]\n")
    (tree / name).write_text(f"[{section}]\n")
    assert source.configuration(tree) == name


def observed(exception="AssertionError", message="wrong value"):
    return {
        "status": "failed" if exception else "passed",
        "timeout": False,
        "exception": exception,
        "message": message,
        "stubs": {},
        "stdout": "",
        "blocks": [["label.py", 8, 9]],
        "changed_frame": False,
    }


def row(ident, *, gap=False):
    return {
        "hypothesis": {"id": ident, "claim": 1, "quote": QUOTE, "kind": "gap" if gap else "core"},
        "test": {"path": "spec/test_label.py", "name": "test_case"},
        "target": "label.py:label",
        "assertion": True,
        "stable": True,
        "old": observed(),
        "new": observed(),
        "repeats": [observed(), observed()],
    }


def review(ident):
    return {"id": ident, "checks_claim": True, "within_scope": True, "direct_assertion": True}


SIDES = [SimpleNamespace(sha="first"), SimpleNamespace(sha="second")]


def test_gap_requires_effective_same_claim_control():
    main, extra = row("base"), row("adjacent", gap=True)
    assert decision.candidates([main, extra]) == [main]
    main["new"] = observed(None)
    extra["hypothesis"]["claim"] = 2
    assert not decision.candidates([main, extra])
    extra["hypothesis"]["claim"] = 1
    assert decision.candidates([main, extra]) == [extra]
    assert extra["control"] == "base"
    main["old"] = observed("PermissionError")
    assert not decision.candidates([main, extra])


def test_identical_failure_environment_and_direct_property():
    main = row("check")
    main["old"] = main["new"] = observed("FileNotFoundError")
    assert not decision.candidates([main])
    main["old"] = main["new"] = observed()
    main["assertion"] = False
    assert not decision.candidates([main])
    main["assertion"] = True
    pending = decision.candidates([main])
    assert pending == [main]
    assert not decision.select(pending, [{**review("check"), "direct_assertion": False}], SIDES)
    assert not decision.select(pending, [{**review("check"), "checks_claim": "yes"}], SIDES)
    assert decision.select(pending, [review("check")], SIDES)


def test_missing_dependency_and_inactive_symbol_do_not_make_controls():
    before = SimpleNamespace(symbols={}, modules={})
    after = SimpleNamespace(symbols={"pkg.py": {"pkg.normalize": 12}}, modules={"pkg.py": "pkg"})
    for missing in ({"module": "dependency"}, {"symbol": "pkg.typo"}, {"symbol": "pkg.normalize"}):
        old = dict(status="invalid", missing=missing, imports={})
        decision.mark_absence(old, {"entered": {}}, "pkg.py", before, after)
        assert old["status"] == "invalid"
    old.update(missing={"module": "pkg"})
    decision.mark_absence(old, {"entered": {"pkg.py": [12]}}, "pkg.py", before, after)
    assert old["status"] == "不存在" and old["absent_target"] == "pkg"
    alias = dict(
        status="invalid",
        missing={"symbol": "temporary.normalize"},
        import_files={"temporary": "pkg.py"},
    )
    decision.mark_absence(alias, {"entered": {"pkg.py": [12]}}, "pkg.py", before, after)
    assert alias["absent_target"] == "pkg.normalize"


def test_added_target_requires_matching_control_and_a_real_project_failure():
    main, gap = row("base"), row("edge", gap=True)
    main["new"] = observed(None)
    for sample in [main, gap]:
        sample["old"].update(status="不存在", absent_target="pkg.new")
    assert not decision.candidates([main, gap])
    gap["new"]["project_error"] = True
    gap["old"]["absent_target"] = "pkg.other"
    assert not decision.candidates([main, gap])
    gap["old"]["absent_target"] = "pkg.new"
    assert decision.candidates([main, gap]) == [gap]
    main["new"] = observed()
    assert not decision.candidates([main, gap])


def test_shared_class_body_or_unrelated_frame_is_not_a_call_control():
    core, gap = row("first"), row("second", gap=True)
    core["new"] = observed(None)
    for case, helper in ((core, "Left"), (gap, "Right")):
        case["hypothesis"]["file"] = "label.py"
        case["old"].update(status="不存在", absent_target=f"label.{helper}")
    gap["new"].update(
        project_error=True,
        frames=[{"file": "label.py", "function": "label"}],
        entered={"label.py": [1, 4, 8]},
    )
    # The passing run executed both class declarations but never called the function.
    core["new"]["entered"] = {"label.py": [1, 4]}
    entries = {"label.py:label": ("label.py", 8)}
    assert decision.candidates([core, gap], entries) == []
    core["new"]["entered"]["label.py"].append(8)
    gap["new"]["frames"][0]["function"] = "unrelated"
    assert decision.candidates([core, gap], entries) == []
    gap["new"]["frames"][0]["function"] = "label"
    # A matching signature alone cannot substitute for a repeated call.
    assert decision.candidates([core, gap], entries) == []
    gap["repeats"] = [gap["new"], gap["new"]]
    assert decision.candidates([core, gap], entries) == [gap]
    gap["old"] = observed("ImportError")
    assert decision.candidates([core, gap], entries) == []


def test_unstable_unreviewed_and_same_origin():
    rows = [row(str(i)) for i in range(6)]
    rows[0]["stable"] = False
    rows[1]["target"] = "other"
    rows[3]["target"] = "second"
    rows[5]["target"] = "third"
    pending = decision.candidates(rows)
    assert len(pending) == 5
    selected = decision.select(pending, [review(str(i)) for i in range(2, 6)], SIDES)
    assert [c["probe"] for c in selected] == ["2", "3", "5"]
    assert selected[0]["same_origin"][0]["probe"] == "4"
    assert not decision.select(pending, [], SIDES)


def test_charge_only_misses_and_admit_before_call(offline, monkeypatch):
    options = offline({"claims": []})
    response = options["provider"].side_effect
    raw = next(response)
    raw["usage"] = {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 50}
    provider = Mock(return_value=raw)
    meter = requests.Requests(budget.Schedule().deadline, provider, options["cache_dir"])
    monkeypatch.setattr(requests, "_rates", lambda: (1, 0.1, 4))
    assert meter.ask("hypotheses", {}) == meter.ask("hypotheses", {}) == {"claims": []}
    stats = meter.summary()
    assert stats["calls"] == stats["cache_hits"] == 1
    assert stats["tokens"] == 120 and stats["estimated_usd"] == pytest.approx(0.000135)
    assert provider.call_args.args[-1]["max_tokens"] == 4096
    with pytest.raises(requests.Limit):
        meter.ask("write", {"context": "x" * 510000})
    assert provider.call_count == 1
    meter.deadline = 0
    with pytest.raises(budget.Exhausted):
        meter.ask("write", {})
    assert "placeholder" not in json.dumps(stats)


def test_offline_miss_does_not_charge(offline):
    meter = requests.Requests(
        budget.Schedule().deadline, Mock(side_effect=model.CacheMiss), offline()["cache_dir"]
    )
    with pytest.raises(model.CacheMiss):
        meter.ask("hypotheses", {})
    assert meter.summary()["calls"] == 0 and meter.spent == 0


def test_prerequisites_are_separate_from_direct_checks():
    later = f"    item.advance()\n    assert item.done  # {QUOTE}\n"
    initial = f"    assert item.ready  # {QUOTE}\n"
    parsed = parse(initial + later)
    assert parsed.preconditions == (2,) and parsed.assertions == (4,)
    event = {"exception": "AssertionError", "frames": [{"file": parsed.path, "line": 2}]}
    assert planning.failed_precondition(parsed, event)
    event["frames"][-1]["file"] = "label.py"
    assert not planning.failed_precondition(parsed, event)
    # Multiple independent behavior checks can share a test.
    explicit = parse(f"    assert item.ready  # behavior: {QUOTE}\n" + later)
    assert explicit.preconditions == ()
    assert parse(initial + f"    assert item.done  # {QUOTE}\n").preconditions == ()
    with pytest.raises(ValueError, match="承诺行为"):
        parse(f"    assert item.ready  # precondition: {QUOTE}\n")


@pytest.mark.parametrize(
    "field", ["stdout", "stderr", "exception", "message", "tail", "return", "result", "value"]
)
def test_interception_is_not_evidence_in_either_version_or_repetition(field):
    for side in ("old", "new", "repeated"):
        item = row("example")
        run = item["repeats"][-1] if side == "repeated" else item[side]
        run[field] = "message: Blocked by local offline run: socket.connect"
        assert decision.environment_failure(run)
        assert not decision.comparable(item)
        assert not decision.candidates([item])
        assert item["reason"] == decision.BLOCKED


def test_plain_nested_return_values_and_circular_containers():
    data = []
    data.append(data)
    assert not decision.offline_blocked({"return": data})
    data.append({"detail": (b"Blocked by local offline run: os.system",)})
    assert decision.offline_blocked({"return": data})
    assert not decision.offline_blocked({"stdout": "Operation blocked by user"})


def test_formatting_differences_restore_source_for_claim_and_cue():
    raw = "Handle **curly**\r\n   “labels” and `some_key`."
    submitted = 'Handle curly "labels" and some_key.'
    entry = claim(submitted, 1)
    entry["gaps"][0]["cue"] = 'curly "labels"'
    issues = []
    core, gap = planning.hypotheses({"claims": [entry]}, "> " + raw, {"label.py"}, issues)
    assert core["quote"] == gap["quote"] == raw
    assert gap["cue"] == "**curly**\r\n   “labels”"
    assert issues == [{"stage": "grounding", "index": 1, "normalized": True}]
    assert (
        planning.quote_span("## Make [labels](path) stable.", "Make labels stable.")
        == "Make [labels](path) stable."
    )
    assert (
        planning.quote_span("Fix\n- **width** and _height_", "Fix width and height")
        == "Fix\n- **width** and _height_"
    )
    assert planning.quote_span("保留**标题**样式", "保留标题样式") == "保留**标题**样式"
    assert planning.quote_span("Use ‘value’", "Use 'value'") == "Use ‘value’"


@pytest.mark.parametrize(
    "original,quote",
    [
        ("Use foo_bar", "Use foobar"),
        ("Alpha Beta", "AlphaBeta"),
        ("Skip exactly 5 items", "Skip 5 items"),
        ("Do not change order", "Do change order"),
        ("Upper", "upper"),
        ("Check **kwargs", "Check kwargs"),
        ("Return -1", "Return 1"),
        ("No matches", "   "),
    ],
)
def test_formatting_does_not_license_rewording(original, quote):
    assert planning.quote_span(original, quote) is None


def test_assertion_quotes_can_wrap_in_adjacent_comments():
    item = parse("    # behavior: Restore **single-line**\n    # labels.\n    assert label('x')\n")
    assert item.assertions == (4,)
    with pytest.raises(ValueError, match="说明原句"):
        parse(f"    assert label('x')  # {QUOTE}\n    assert label('y')\n")


def test_receipts_calibrate_next_request_but_do_not_anticipate_cache_hits(offline, monkeypatch):
    monkeypatch.setattr(requests, "_rates", lambda: (1, 0.01, 4))
    response = next(offline({"source": "done"})["provider"].side_effect)
    response["usage"] = {
        "prompt_tokens": 4000,
        "completion_tokens": 100,
        "prompt_cache_hit_tokens": 2000,
    }
    provider = Mock(return_value=response)
    meter = requests.Requests(budget.Schedule().deadline, provider, offline()["cache_dir"])
    common = "x" * 20000
    meter.ask("write", {"body": common, "sequence": 1})
    assert meter.spent == pytest.approx(0.00242)
    meter.spent = 0.490
    meter.ask("write", {"body": common, "sequence": 2})
    second = meter.log[-1]
    assert second["samples"] == 1 and second["forecast_usd"] < 0.010
    assert 4000 <= second["estimated_input"] < 5000 and 100 <= second["estimated_output"] < 500
    assert 100 < provider.call_args.args[-1]["max_tokens"] < 4096
    assert meter.spent == pytest.approx(0.49242)
    assert meter.summary()["estimated_usd"] == pytest.approx(0.00484)
    meter.spent = 0.499
    with pytest.raises(requests.Limit):
        meter.ask("write", {"body": common, "sequence": 3})
    assert provider.call_count == 2


def test_reservation_excludes_unconfirmed_estimates_and_prefers_same_stage():
    body = {"messages": ["request" * 400], "max_tokens": 4096}
    rates = (2, 0.1, 4)
    first = requests.reservation("write", body, [], rates, 0.5)
    history = [{**first, "stage": "write", "reserved_usd": 0.01}]
    assert requests.reservation("write", body, history, rates, 0.5) == first
    history.append(
        {**first, "stage": "plan", "input_tokens": 800, "output_tokens": 1400, "usd": 0.01}
    )
    cross = requests.reservation("write", body, history, rates, 0.5)
    assert cross["samples"] == 1 and cross["estimated_output"] > 1400
    history.append(
        {**first, "stage": "write", "input_tokens": 770, "output_tokens": 350, "usd": 0.01}
    )
    local = requests.reservation("write", body, history, rates, 0.5)
    assert local["samples"] == 1 and local["estimated_output"] < 600
    assert (
        requests.reservation("write", {**body, "max_tokens": 128}, history, rates, 0.5)[
            "estimated_output"
        ]
        == 128
    )


def test_compact_plans_use_the_same_grounding_and_input_checks():
    short = {
        "file": "label.py",
        "quote": QUOTE,
        "input": "value",
        "expected": "one line",
        "gap": {"cue": "labels", "dimension": "lines", "input": "value", "expected": "one line"},
    }
    answer = planning.expand_compact({"claims": [short, {**short, "quote": "NOT in explanation"}]})
    issues = []
    (core,) = planning.hypotheses(answer, QUOTE, {"label.py"}, issues)
    assert core["kind"] == "core" and [i["stage"] for i in issues] == ["contrast", "quote"]
    assert planning.expand_compact({"claims": []}) == {"claims": []}
    with pytest.raises(ValueError):
        planning.expand_compact({"claims": [None]})
