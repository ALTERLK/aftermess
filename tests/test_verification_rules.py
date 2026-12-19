import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aftermess import budget, model
from aftermess.verification import decision, planning, requests, source

QUOTE = "Restore single-line labels."
SCENE = {"file": "label.py", "scenario": "a name", "expected": "one line"}


def claim(quote, n=0):
    return {
        "quote": quote,
        "core": SCENE,
        "gaps": [{**SCENE, "scenario": f"gap {i}"} for i in range(n)],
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


def parse(body, **kw):
    return planning.parse_test(
        {"source": "def test_label():\n" + body, **kw},
        {"quote": QUOTE, "id": "p001"},
        "spec",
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
        parse("    monkeypatch.setitem(sys.modules, 'pkg', substitute)\n" + valid)
    with pytest.raises(ValueError, match="替身"):
        parse(valid, stubs=["../pkg"])


@pytest.mark.parametrize(
    "body",
    [
        "from unittest.mock import Mock as X",
        "monkeypatch.setattr(service, 'read', lambda: 0)",
        "service.read = lambda: 0",
        "mocker.patch('pkg.reader')",
        "class Substitute: pass",
    ],
)
def test_internal_substitution_is_rejected(body):
    with pytest.raises(ValueError):
        parse(f"    {body}\n    assert service.read()  # {QUOTE}\n")


def test_declared_module_must_also_be_installed_in_the_test():
    assertion = f"    assert label('x')  # {QUOTE}\n"
    with pytest.raises(ValueError, match="一致"):
        parse(assertion, stubs=["absent_plugin"])
    source_text = "    monkeypatch.setitem(sys.modules, 'absent_plugin', plugin)\n" + assertion
    assert parse(source_text, stubs=["absent_plugin"]).stubs == ("absent_plugin",)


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
