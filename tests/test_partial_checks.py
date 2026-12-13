import json
from dataclasses import replace

import pytest

from aftermess import adapters, cards, compare, context, pipeline, runner
from aftermess.schema import Check, Claim, Pair, Plan, Probe


def observed(text="", **extra):
    row = dict(stdout=text, message=None, exception=None, exit_code=0, timeout=False)
    return {**row, **extra}


def paired(old, new):
    return Pair(
        "trial",
        python_executable="",
        python_version="",
        **runner.summarize([old, dict(old)], [new, dict(new)]),
    )


def review(pair, check=None, adapter="direct"):
    check = check or Check("no_error")
    claim = Claim("promise", "Repair ticket formatting.", "fix", "x", "tickets", "format")
    plan = Plan("x", claim_id=claim.id, check=check, adapter=adapter)
    log = pipeline.Diagnostics()
    result = pipeline.review(
        [Probe(plan, ["text"], {})], [pair], {"x": "format.py:label"}, [claim], (), diagnostics=log
    )
    return result, log


def test_old_timeout_retains_stable_failure_and_marks_missing_control():
    late = observed("unfinished", timeout=True, exit_code=-1)
    new = observed(exception="ArithmeticError", message="division failed", exit_code=1)
    pair = paired(late, new)
    pair.old[1]["stdout"] = "different partial output"
    (card,), log = review(pair)
    report = cards.as_dict(card)
    assert report["kind"] == "not_fixed" and "对照缺失" in report["description"]
    assert report["missing_control"] == "旧版超时" and report["raw"]["new"] == new
    assert log.comparable_count == 1 and not log.unavailable
    (detail,) = log.partial_checks
    assert detail["checked"] == "new" and not detail["passed"]
    assert detail["output"] == new and detail["timeout"] == "old"


@pytest.mark.parametrize(
    "side,passed", [("new", True), ("new", False), ("old", True), ("old", False)]
)
def test_single_available_output_is_checked_against_the_promise(side, passed):
    result = observed("ready" if passed else "malformed")
    late = observed("incomplete", timeout=True)
    pair = paired(late, result) if side == "old" else paired(result, late)
    found, log = review(pair, Check("equals", "ready"))
    assert bool(found) == (side == "old" and not passed)
    assert log.partial_checks[0]["passed"] == passed
    assert log.partial_checks[0]["output"] == result
    if side == "new":
        assert log.status == "未覆盖" and "新版超时" in log.reason


def test_partial_output_is_never_a_comparison_or_a_successful_control():
    late = observed(timeout=True)
    good = observed("good")
    bad = observed("bad")
    for pair, op in [(paired(late, late), "no_error"), (paired(late, bad), "unchanged")]:
        selected, log = review(pair, Check(op))
        assert not selected and not log.partial_checks and log.unavailable
    claim = Claim("k", "Repair formatting.", "fix", "x", "input", "output")
    plan = Plan("x", claim_id="k", check=Check("equals", "good"))
    probes = [Probe(plan, [arg], {}) for arg in ["sample", "second"]]
    pairs = [paired(late, good), replace(paired(bad, bad), name="same")]
    assert not pipeline.review(probes, pairs, {"x": "f.py:format"}, [claim], ())
    unstable = paired(late, bad)
    unstable.new[1]["stdout"] = "good"
    selected, log = review(unstable)
    assert not selected and log.unstable and not log.partial_checks


def test_timeout_does_not_validate_a_failure_to_import():
    found, log = review(
        paired(observed(timeout=True), observed(exception="ModuleNotFoundError", exit_code=1))
    )
    assert not found and log.status == "未覆盖" and "导入失败" in log.reason
    assert "另一版超时" in log.reason


@pytest.mark.parametrize(
    "message",
    [
        'Traceback (most recent call last):\n  File "line", line 12\nValueError: range',
        "starting\nLookupError: bad index\n",
        "lib.results.FormatException: cannot read input\r\n",
    ],
)
def test_no_error_rejects_python_diagnostics_from_successful_commands(message):
    old = observed(json.dumps({"exit_code": 0, "stderr": "", "stdout": "ok"}))
    for key in ("stdout", "stderr"):
        row = {"exit_code": 0, "stderr": "", "stdout": "", key: message}
        for adapter, data in [("cli", row), ("scenario", [row])]:
            (card,), _ = review(paired(old, observed(json.dumps(data))), adapter=adapter)
            assert card.finding.kind == "not_fixed"
    assert not compare.passes(Check("no_error"), observed(message), old)


@pytest.mark.parametrize(
    "message",
    [
        "Error: enter a positive number",
        "This example contains a Traceback (most recent call last):",
        "Expected error:\nValueError: blank",
        "ValueError: blank\nRecovered successfully.",
        "Handled AttributeError: missing",
        "  UsageError: port must be a number",
    ],
)
def test_expected_messages_are_not_python_failures(message):
    direct = observed(message)
    command = observed(json.dumps({"exit_code": 0, "stdout": message, "stderr": ""}))
    assert compare.passes(Check("no_error"), direct, direct)
    assert compare.passes(Check("no_error"), command, command, "cli")
    assert compare.passes(Check("no_error"), observed(json.dumps("KeyError: data")), direct)


def test_caught_failure_does_not_replace_a_normal_return_value(box):
    body = """\
def read(channel):
    import sys, traceback
    try:
        int('0')
    except ValueError as exc:
        if channel == 'out':
            print(type(exc).__name__ + ': ' + str(exc))
        else:
            traceback.print_exc(file=sys.stderr)
    return 7
"""
    old = box.commit(body, "Read a number")
    new = box.commit(body.replace("int('0')", "int('x')"), "Change the number")
    ctx = context.collect(box.repo, old, new)
    scripts = []
    for channel in ("out", "err"):
        plan = Plan(ctx.targets[0].id, args=[channel], check=Check("no_error"))
        path = box.root / (channel + ".py")
        path.write_bytes(adapters.render(Probe(plan, plan.args, {}), ctx).encode())
        scripts.append(path)
    pairs = runner.run_pair(box.repo, old, new, scripts)
    for pair, key in zip(pairs, ["captured_stdout", "stderr"], strict=True):
        assert pair.stable and pair.old[0]["stdout"] == pair.new[0]["stdout"]
        assert json.loads(pair.new[0]["stdout"]) == 7
        assert "ValueError" in pair.new[0][key] and not pair.new[0]["exit_code"]
        (card,), _ = review(pair)
        assert card.finding.kind == "not_fixed"
