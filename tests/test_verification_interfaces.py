"""Exercise interface additions with synthetic signatures and isolated checkouts."""

import ast
from types import SimpleNamespace

import pytest

from aftermess.verification import decision, engine, interfaces

PATH = "sample.py"
TEST = "test_shapes.py"
QUOTE = "Allow every positive level."
CORE = {"file": PATH, "scenario": "level", "input": "1", "expected": "accepted"}
GAP = {**CORE, "scenario": "next level", "input": "2", "cue": "every", "dimension": "level"}
PLAN = {"claims": [{"quote": QUOTE, "core": CORE, "gaps": [GAP]}]}
YES = {"reviews": [{"id": "p002", "checks_claim": True, "within_scope": True}]}


def revision(text, blocks):
    return SimpleNamespace(
        modules={PATH: "sample"},
        blocks={PATH: blocks},
        interfaces={PATH: interfaces.declarations(ast.parse(text))},
    )


def check(
    old_code,
    new_code,
    call,
    *,
    error="TypeError",
    message=None,
    blocks=((1, 4),),
    entered=(1,),
    rejected=(),
):
    test = SimpleNamespace(path=TEST, source=f"def test_it():\n    {call}\n")
    old = dict(
        status="invalid",
        exception=error,
        message=message or "set_level() got an unexpected keyword argument 'level'",
        frames=[{"file": TEST, "line": 2}],
        rejected_options=rejected,
    )
    new = {
        "status": "passed",
        "entered": {PATH: entered},
        "blocks": [[PATH, a, b] for a, b in blocks],
    }
    decision.mark_absence(old, new, PATH, revision(old_code, ()), revision(new_code, blocks), test)
    return old


def test_changed_keyword_requires_added_signature_and_execution():
    first = "def set_level(): pass"
    second = "def set_level(*, level=1): pass"
    call = "set_level(level=1)"
    assert check(first, second, call)["absent_target"] == "sample.set_level:keyword:level"
    assert check(second, second, call)["status"] == "invalid"
    assert check(first, second, call, entered=())["status"] == "invalid"
    assert check(first, second, call, blocks=((3, 5),))["status"] == "invalid"
    assert check(first, second, "set_level(value=1)")["status"] == "invalid"
    assert check(first, second, "other(level=1)")["status"] == "invalid"
    assert check(first, "def unrelated(level): pass", call)["status"] == "invalid"
    assert check(first, second, call, error="PermissionError")["status"] == "invalid"


def test_extra_field_and_generated_constructor():
    first = "class Record: pass"
    second = "class Record:\n    level: int"
    call = "Record(level=3)"
    failure = dict(
        error="ValidationError",
        message=(
            "1 validation error for Record\nlevel\n  Extra inputs are not permitted [type=extra_forbidden]"
        ),
    )
    assert check(first, second, call, **failure)["status"] == "不存在"
    assert check(second, second, call, **failure)["status"] == "invalid"
    assert check(first, second, "Record(mode=2)", **failure)["status"] == "invalid"
    assert (
        check(
            first,
            second,
            call,
            message=("Record.__init__() got an unexpected keyword argument 'level'"),
        )["status"]
        == "不存在"
    )
    failure["message"] = failure["message"].replace("extra_forbidden", "int_parsing")
    assert check(first, second, call, **failure)["status"] == "invalid"


@pytest.mark.parametrize("after", ["str", "Literal['day', 'night']"])
def test_old_choice_must_exclude_the_value_and_new_choice_must_accept_it(after):
    first = "class Style:\n    tone: Literal['day']"
    second = "class Style:\n    tone: " + after
    failure = dict(
        error="ValidationError",
        message=(
            "1 validation error for Style\ntone\n  selection not supported [type=literal_error]"
        ),
    )
    call = "Style(tone='night')"
    assert check(first, second, call, **failure)["status"] == "不存在"
    assert check(first, first, call, **failure)["status"] == "invalid"
    assert check(first, second, "Style(tone='day')", **failure)["status"] == "invalid"
    assert check(first, "class Style:\n    tone: int", call, **failure)["status"] == "invalid"
    assert check(first, "class Other:\n    tone: str", call, **failure)["status"] == "invalid"


def test_option_needs_parser_rejection_and_a_new_declaration():
    first = "def run(): pass"
    second = "def run(): parser.add_argument('--level')"
    call = "run(['--level=3'])"
    failure = dict(error="SystemExit", message="2", rejected=["--level"])
    assert check(first, second, call, **failure)["status"] == "不存在"
    assert check(second, second, call, **failure)["status"] == "invalid"
    assert check(first, second, "run(['--other'])", **failure)["status"] == "invalid"
    assert (
        check(first, second, call, error="SystemExit", message="unrecognized arguments: --level")[
            "status"
        ]
        == "invalid"
    )


def test_two_different_keywords_cannot_share_a_control():
    def row(key, kind):
        new = {"status": "passed" if kind == "core" else "failed", "project_error": True}
        return dict(
            hypothesis=dict(claim=1, id=key, kind=kind),
            stable=True,
            repeats=[],
            old=dict(status="不存在", absent_target=key, absent_interface=True),
            new=new,
        )

    low, high = row("low", "core"), row("high", "core")
    gap = row("low", "gap")
    assert not decision.candidates([high, gap])
    assert decision.candidates([low, high, gap]) == [gap]
    assert gap["control"] == "low"
    gap["new"]["project_error"] = False
    assert not decision.candidates([low, gap])


@pytest.mark.parametrize("cli", [False, True])
def test_new_interface_supports_a_core_and_a_project_failure(box, offline, cli):
    if cli:
        earlier = later = (
            "import argparse\ndef adjust(argv):\n    parser = argparse.ArgumentParser()\n"
        )
        earlier += "    return parser.parse_args(argv)\n"
        later += (
            "    parser.add_argument('--level', type=int)\n"
            "    level = parser.parse_args(argv).level\n"
        )
        call = "adjust(['--level', '{}'])"
    else:
        earlier = "def adjust(): return True\n"
        later = "def adjust(*, level=1):\n"
        call = "adjust(level={})"
    later += "    if level == 2: raise ValueError('unsupported level')\n    return True\n"
    a = box.commit(earlier, "Original interface")
    b = box.commit(later, "Allow levels")

    def example(value):
        return {
            "source": (
                "from sample import adjust\n"
                "def test_level():\n"
                f"    assert {call.format(value)}  # {QUOTE}\n"
            )
        }

    result = engine.audit(box.repo, a, b, QUOTE, **offline(PLAN, example(1), example(2), YES))
    core, gap = result["diagnostics"]["tests"]
    assert core["old"]["status"] == "不存在", core["old"]
    assert core["new"]["status"] == "passed"
    assert gap["old"]["absent_target"] == core["old"]["absent_target"]
    assert result["diagnostics"]["comparable_count"] == 2
    assert result["cards"][0]["control"] == "p001"
    assert result["cards"][0]["probe"] == "p002"
