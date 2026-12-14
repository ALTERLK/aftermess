import json
from dataclasses import replace

from aftermess import cards, pipeline, regression, runner
from aftermess.normalize import failure_signature
from aftermess.schema import Check, Claim, Finding, Pair, Plan, Probe


def finding(text, *, kind="side_effect", target="t1", cause="", value="after"):
    claim = (
        Claim("k1", "Actual quote", "fix", target, "input", "result")
        if kind == "not_fixed"
        else None
    )
    probe = Probe(Plan(target=target, claim_id=claim.id if claim else None), [text], {})
    run = {"stdout": "before", "exception": None, "message": None, "timeout": False, "exit_code": 0}
    pair = Pair(
        text, [run] * 2, [{**run, "stdout": value}] * 2, True, "changed", False, "python", "3.12"
    )
    return Finding(kind, probe, pair, claim, cause)


def test_select_merges_by_cause_and_prefers_reproducible_short_inputs(review_context):
    findings = [
        finding("long input", cause="same"),
        finding("b", cause="same"),
        finding("c", cause="another"),
        finding("word", kind="not_fixed"),
        finding("a very long word", kind="not_fixed"),
        finding("excess", cause="excess"),
    ]
    selected = cards.select(findings, limit=40, ctx=review_context)
    assert [c.finding.probe.args[0] for c in selected] == ["word", "b", "c"]
    assert cards.select(list(reversed(findings)), ctx=review_context) == selected
    assert len(cards.select(findings, limit=1)) == 1
    assert not cards.select(findings, limit=0)
    record = cards.as_dict(selected[0])
    assert record["quote"] == "Actual quote" and record["function"] == "src/example.py:clean"
    assert record["input"]["args"] == ["word"]
    assert [record[k]["stdout"] for k in ("old", "new")] == ["before", "after"]
    assert cards.as_dict(selected[1])["quote"] is None


def test_ordinary_findings_keep_distinct_targets_and_effects():
    examples = [
        finding("x"),
        finding("y"),
        finding("w", target="t2"),
        finding("z", value="different"),
    ]
    selected = cards.select(examples)
    assert [c.finding.probe.args for c in selected] == [["w"], ["x"], ["z"]]
    assert not cards.select([])


def test_explicit_shared_cause_can_span_multiple_targets():
    rows = [
        finding("example", target="t1", cause="shared"),
        finding("x", target="t2", cause="shared"),
    ]
    selected = cards.select(rows)
    assert len(selected) == 1 and selected[0].finding == rows[1]


def test_duplicate_aliases_are_grouped_by_resolved_function_and_effect():
    one = replace(finding("sample", target="a"), group=("str to str",))
    alias = replace(finding("sample", target="b"), group=("str to str",))
    other = replace(finding("other", target="b"), group=("str to list",))
    names = {"a": "file.py:decode", "b": "file.py:decode"}
    assert len(cards.select([one, alias, other], functions=names)) == 2
    assert (
        len(cards.select([one, alias, other], functions={**names, "b": "different.py:decode"})) == 3
    )


def failure(name, text, *, target="node", rank=3, error="LookupError"):
    row = finding(name, target=target, cause=name)
    for run in row.evidence.new:
        run.update(exit_code=1, exception=error, message=text)
    return replace(row, priority=rank)


def test_failure_groups_use_the_highest_score_before_the_card_limit():
    weak = failure("a", "bad <Reader at 0x1a>\r\nin /tmp/tmpabc123/input")
    strong = failure("larger", " bad <Reader at 0xf0>\nin /tmp/tmpxyz123/input ", rank=5)
    items = [weak, strong, failure("line", "line 7"), failure("field", "line 8")]
    chosen = cards.select(items)
    assert chosen == cards.select(items[::-1])
    assert len(chosen) == 3 and chosen[0].finding == strong
    assert chosen[0].same_origin == (weak,)
    assert cards.select(items, limit=1) == chosen[:1]
    report = cards.as_dict(chosen[0])
    assert report["priority"] == 5
    (other,) = report["same_origin"]
    assert (other["status"], other["probe"], other["priority"]) == ("同源", "a", 3)
    assert other["input"]["args"] == ["a"]


def test_failure_identity_requires_same_resolved_target_type_and_message():
    original = failure("one", "key 1")
    alias = failure("another", "key 1", target="alias")
    assert len(cards.select([original, alias])) == 2
    names = {"node": "store.py:fetch", "alias": "store.py:fetch"}
    assert len(cards.select([original, alias], functions=names)) == 1
    other = failure("two", "key 2")
    changed = failure("other", "key 1", error="RuntimeError")
    assert len(cards.select([original, other, changed])) == 3
    # If the two new runs name different failures, neither is a shared signature.
    alias.evidence.new[1] = {**alias.evidence.new[1], "message": "key 2"}
    assert len(cards.select([original, alias], functions=names)) == 2


def test_tracebacks_merge_across_checks_and_are_listed_in_reports():
    claim = Claim("k", "Repair label creation.", "fix", "node", "bad name", "label")
    probes, pairs = [], []
    for index, check in enumerate([Check("no_error"), Check("not_contains", "stale")]):
        plan = Plan("node", claim.id, "cli", check=check, entry=f"cmd{index}")
        probes.append(Probe(plan, ["batch"], {}))
        text = (
            f'Traceback (most recent call last):\n  File "worker.py", line {index + 1}\n'
            "RuntimeError: stale label\n\nclosing stream\n"
        )
        stream = "stdout" if index == 0 else "stderr"
        result = {"exit_code": 0, "stdout": "", "stderr": ""}
        result[stream] = text
        pair = finding(f"read{index}", value=json.dumps(result)).evidence
        for run in pair.old:
            run.update(timeout=True, exit_code=1)
        pairs.append(replace(pair, **runner.summarize(pair.old, pair.new)))
    log = pipeline.Diagnostics()
    selected = pipeline.review(
        probes, pairs, {"node": "labels.py:make"}, [claim], (), diagnostics=log
    )
    (card,) = selected
    assert card.finding.evidence.name == "read0"
    assert cards.as_dict(card)["same_origin"][0]["probe"] == "read1"
    assert [c["status"] for c in log.candidates] == ["出卡", "同源"]
    assert log.candidates[1]["same_origin_as"] == "read0"
    report = regression.Report([regression.CaseResult("batch", selected, diagnostics=log)])
    assert "read0 · 同源 read1" in report.markdown()


def test_no_signature_for_handled_output_or_ambiguous_failures():
    one = finding("normal", value="Expected error:\nValueError: missing").evidence.new[0]
    assert failure_signature(one, "direct") is None
    nested = [
        {"status": 500, "exception": "ValueError", "message": "missing"},
        {"exit_code": 1, "stderr": "RuntimeError: incomplete"},
    ]
    assert failure_signature({**one, "stdout": json.dumps(nested)}, "scenario") is None
    assert failure_signature({**one, "stdout": json.dumps(nested[0])}, "http") == (
        "ValueError",
        "missing",
    )
