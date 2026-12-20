import json
from pathlib import Path

import pytest

from aftermess import __main__ as cli
from aftermess.verification import engine

QUOTE = "Accept surrounding whitespace on numeric fields."
SOURCE = "def valid(text):\n    return text.isdecimal()\n"
FIX = 'def valid(text):\n    return text.strip(" ").isdecimal()\n'
CENTRE = {"file": "sample.py", "scenario": "padding", "input": " 12 ", "expected": "accepted"}
EDGE = {
    **CENTRE,
    "scenario": "tab padding",
    "input": "\t12\t",
    "cue": "whitespace",
    "dimension": "padding character",
}
PLAN = {"claims": [{"quote": QUOTE, "core": CENTRE, "gaps": [EDGE]}]}


def example(value):
    return {
        "source": (
            "from sample import valid\n"
            "def test_field():\n"
            f"    # {QUOTE}\n"
            f"    assert valid({value!r})\n"
        )
    }


def yes(ident):
    return {
        "reviews": [
            {"id": ident, "checks_claim": True, "within_scope": True, "direct_assertion": True}
        ]
    }


def setup_repo(box):
    return box.commit(SOURCE, "Check digits"), box.commit(FIX, "Handle surrounding spaces")


def test_adjacent_failure_from_command_through_cache(box, offline, capsys):
    a, b = setup_repo(box)
    opts = offline(
        PLAN,
        {"source": "def test_broken(: pass"},
        example(" 12 "),
        example("\t12\t"),
        yes("p002"),
    )
    cmd = [
        "audit",
        "--engine",
        "tests",
        "--problem-statement",
        "Optional context",
        str(box.repo),
        a,
        b,
        QUOTE,
    ]
    worktrees = box.worktrees()
    assert cli.main(cmd, **opts) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "有卡", data["diagnostics"]
    assert data["engine"] == "tests"
    assert data["usage"]["calls"] == 5
    assert data["diagnostics"]["repair_counts"] == {"1": 1, "0": 1}
    assert data["diagnostics"]["coverage"]["fraction"] == 1
    (card,) = data["cards"]
    assert card["quote"] == QUOTE
    assert card["control"] == "p001"
    assert card["new"]["exception"] == card["old"]["exception"] == "AssertionError"
    assert card["reproduce"]["old"]["revision"] == a
    assert card["reproduce"]["new"]["command"].endswith("test_aftermess_p002.py::test_field'")
    assert card["input"]["source"] == example("\t12\t")["source"]
    log = data["diagnostics"]["tests"]
    assert len(log[-1]["repeats"]) == 2
    assert log[0]["new"]["status"] == "passed"
    assert log[0]["old"]["status"] == "failed"
    calls = opts["provider"].call_args_list
    prompt = json.loads(calls[0].args[-1]["messages"][-1]["content"])
    assert prompt["problem"] == "Optional context"
    assert prompt["changes"]["new"]["sample.py"]["definitions"] == [FIX]
    assert "feedback" in json.loads(calls[2].args[-1]["messages"][-1]["content"])
    assert cli.main(cmd, **opts) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["status"] == "有卡"
    assert replay["usage"]["calls"] == 0
    assert replay["usage"]["cache_hits"] == 5
    assert box.worktrees() == worktrees
    assert box.git("status", "--porcelain") == b""


def test_equal_core_failure_needs_direct_assertion(box, offline):
    a, b = setup_repo(box)
    plan = {"claims": [{"quote": QUOTE, "core": EDGE}]}
    result = engine.audit(box.repo, a, b, QUOTE, **offline(plan, example("\t2"), yes("p001")))
    (card,) = result["cards"]
    assert card["kind"] == "not_fixed"
    assert result["diagnostics"]["tests"][0]["needs_direct_check"]


@pytest.mark.parametrize(
    ("original", "definition", "setup", "call", "missing"),
    [
        ("", "def valid(text):", "from sample import valid", "valid", "sample.valid"),
        (
            "class Field: pass\n",
            "class Field:\n def valid(self, text):",
            "import sample",
            "sample.Field().valid",
            "sample.Field.valid",
        ),
    ],
)
def test_new_target_can_supply_a_control(box, offline, original, definition, setup, call, missing):
    a = box.commit(original or "LIMIT = 2\n", "Starting point")
    b = box.commit(
        definition
        + "\n    return int(text.strip(' '), 10) > 0 if text.strip(' ').isdigit() else 1 / 0\n",
        "Add validator",
    )

    def run(value):
        return {"source": f"{setup}\ndef test_it():\n    assert {call}({value!r})  # {QUOTE}\n"}

    result = engine.audit(
        box.repo, a, b, QUOTE, **offline(PLAN, run(" 12 "), run("\t12\t"), yes("p002"))
    )
    core, adjacent = result["diagnostics"]["tests"]
    assert core["old"]["status"] == "不存在", core["old"]
    assert core["old"]["absent_target"] == adjacent["old"]["absent_target"] == missing
    assert core["new"]["status"] == "passed"
    assert adjacent["new"]["project_error"] and adjacent["stable"]
    assert result["diagnostics"]["comparable_count"] == 2
    (card,) = result["cards"]
    assert card["control"] == "p001" and card["old"]["status"] == "不存在"
    assert card["new"]["exception"] == "ZeroDivisionError"


def test_auxiliary_import_order_does_not_hide_a_shared_new_call(box, offline):
    a = box.commit("WIDTH = 8\n", "Initial constants")
    b = box.commit(
        """class Spaces:
    padding = ' '

class Tabs:
    padding = '\\t'

def expose(fn):
    return fn

@expose
def valid(value):
    if not value.strip(' ').isdecimal():
        raise ValueError('invalid number')
    return True
""",
        "Validate padded fields",
    )

    def run(helper):
        return {
            "source": (
                f"from sample import {helper}, valid\n"
                "def test_padding():\n"
                f"    padding = {helper}.padding\n"
                f"    assert valid(padding + '12' + padding)  # {QUOTE}\n"
            )
        }

    result = engine.audit(
        box.repo, a, b, QUOTE, **offline(PLAN, run("Spaces"), run("Tabs"), yes("p002"))
    )
    core, gap = result["diagnostics"]["tests"]
    assert core["old"]["absent_target"] == "sample.Spaces"
    assert gap["old"]["absent_target"] == "sample.Tabs"
    (card,) = result["cards"]
    assert card["control"] == "p001" and card["control_target"] == "sample.py:valid"
    assert card["new"]["exception"] == "ValueError"


def test_empty_scope_and_unusable_environment_do_not_produce_cards(box, offline):
    a, b = setup_repo(box)
    result = engine.audit(box.repo, a, b, QUOTE, **offline({"claims": []}))
    assert result["status"] == "超出范围"
    assert result["cards"] == []
    result = engine.audit(box.repo, a, b, QUOTE, python=Path("nothing/here"), **offline())
    assert result["status"] == "无法评估"
    assert result["usage"]["calls"] == 0


def test_four_misses_stop_repairing(box, offline):
    a, b = setup_repo(box)
    invalid = {"source": "def test_field():\n    assert False"}
    result = engine.audit(
        box.repo,
        a,
        b,
        QUOTE,
        **offline({"claims": [{"quote": QUOTE, "core": EDGE}]}, *[invalid] * 4),
    )
    assert result["status"] == "未覆盖"
    assert result["diagnostics"]["repair_counts"] == {"3": 1}
    assert len(result["diagnostics"]["tests"][0]["attempts"]) == 4


@pytest.mark.parametrize("other", ["--include-side-effects", "--plan-only"])
def test_incompatible_modes_are_explicit(other, capsys):
    assert cli.main(["audit", ".", "a", "b", "msg", "--engine", "tests", other]) == 1
    assert "tests engine" in capsys.readouterr().err


def test_setup_failure_is_repaired_before_comparing(box, offline):
    a, b = setup_repo(box)
    plan = {"claims": [{"quote": QUOTE, "core": CENTRE}]}
    bad = {
        "source": (
            "from sample import valid\n"
            "def test_field():\n"
            "    prepared = valid('bad')\n"
            f"    # precondition: {QUOTE}\n"
            "    assert prepared\n"
            f"    assert valid(' 12 ')  # behavior: {QUOTE}\n"
        )
    }
    opts = offline(plan, bad, example(" 12 "))
    result = engine.audit(box.repo, a, b, QUOTE, **opts)
    (row,) = result["diagnostics"]["tests"]
    assert row["repairs"] == 1 and len(row["attempts"]) == 2
    assert row["attempts"][0]["new"]["blocks"]
    assert "前置断言" in row["attempts"][0]["error"]
    assert row["new"]["status"] == "passed" and row["old"]["status"] == "failed"
    assert result["status"] == "已检查无卡" and not result["cards"]
    prompt = json.loads(opts["provider"].call_args.args[-1]["messages"][-1]["content"])
    assert "前置断言" in prompt["feedback"]["error"]


@pytest.mark.parametrize(
    "statement",
    [
        "return {'detail': 'Blocked by local offline run: socket.connect'}",
        "print('Blocked by local offline run: os.system'); return True",
        "raise RuntimeError('Blocked by local offline run: socket.bind')",
    ],
)
def test_offline_interception_cannot_supply_a_control_or_a_card(box, offline, statement):
    a = box.commit(SOURCE, "Initial check")
    b = box.commit("def valid(text):\n    " + statement + "\n", "Change validation")
    plan = {"claims": [{"quote": QUOTE, "core": CENTRE}]}
    result = engine.audit(box.repo, a, b, QUOTE, **offline(plan, example(" 12 ")))
    assert result["status"] == "无法评估" and not result["cards"]
    log = result["diagnostics"]
    assert log["unassessable"] == ["p001"]
    assert log["tests"][0]["new"]["offline_blocked"]
    assert log["comparable_count"] == 0 and result["usage"]["calls"] == 2


def test_truncated_plan_gets_one_compact_retry_then_reuses_it(offline):
    compact = {
        "claims": [
            {
                "quote": QUOTE,
                "file": "sample.py",
                "input": " 5 ",
                "expected": "accepted",
                "gap": {
                    "cue": "whitespace",
                    "dimension": "padding",
                    "input": "\\t5",
                    "expected": "accepted",
                },
            }
        ]
    }
    opts = offline({}, compact)
    first, second = list(opts["provider"].side_effect)
    first["choices"][0] = {"finish_reason": "length", "message": {"content": "{bad"}}
    opts["provider"].side_effect = [first, second]
    meter = engine.Requests(engine.budget.Schedule().deadline, opts["provider"], opts["cache_dir"])
    issues = []
    answer = engine._plan(meter, {"explanation": QUOTE}, issues)
    core, gap = engine.planning.hypotheses(answer, QUOTE, {"sample.py"}, [])
    assert core["input"] == " 5 " and gap["input"] != core["input"]
    assert issues[0]["stage"] == "hypotheses"
    assert engine._plan(meter, {"explanation": QUOTE}, []) == answer
    assert [r["stage"] for r in meter.log] == ["hypotheses", "hypotheses_compact"]
    assert meter.hits == 1 and opts["provider"].call_count == 2


def test_compact_fallback_does_not_loop_or_retry_invalid_json(offline):
    for reason, count in (("length", 2), ("stop", 1)):
        opts = offline()
        opts["provider"].side_effect = None
        opts["provider"].return_value = {
            "choices": [{"finish_reason": reason, "message": {"content": "{"}}]
        }
        meter = engine.Requests(
            engine.budget.Schedule().deadline, opts["provider"], opts["cache_dir"]
        )
        with pytest.raises(ValueError):
            engine._plan(meter, {"explanation": QUOTE}, [])
        assert opts["provider"].call_count == count
        assert not list(opts["cache_dir"].glob("*.json"))
