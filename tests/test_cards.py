from aftermess import cards
from aftermess.schema import Claim, Finding, Pair, Plan, Probe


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
    from dataclasses import replace

    one = replace(finding("sample", target="a"), group=("str to str",))
    alias = replace(finding("sample", target="b"), group=("str to str",))
    other = replace(finding("other", target="b"), group=("str to list",))
    names = {"a": "file.py:decode", "b": "file.py:decode"}
    assert len(cards.select([one, alias, other], functions=names)) == 2
    assert (
        len(cards.select([one, alias, other], functions={**names, "b": "different.py:decode"})) == 3
    )
