"""Exercise the public normalization and comparison interfaces without cached answers."""

import json
from dataclasses import replace

import pytest

from aftermess import cards, pipeline, runner
from aftermess.compare import compare
from aftermess.judge import score
from aftermess.normalize import normalize, value
from aftermess.schema import Card, Check, Claim, Pair, Plan, Probe


def run(text="", exc=None, msg=None):
    return dict(stdout=text, exception=exc, message=msg, timeout=False, exit_code=int(bool(exc)))


def pair(old, new):
    return Pair(
        "p001.py",
        python_executable="py",
        python_version="3.12",
        **runner.summarize([old, dict(old)], [new, dict(new)]),
    )


def task(op="equals", expected="correct", kind="fix"):
    c = Claim("a", "Handle a value.", kind, "t1", "input", "output")
    p = Plan("t1", claim_id="a", check=Check(op, expected))
    return c, Probe(p, ["example"], {})


def test_empty_scores_and_unavailable_inputs():
    p = Pair("sample", [], [], True, "unchanged", False, "", "")
    assert normalize(p, None) is None
    assert compare(None, Probe(Plan("f"), [], {}), p) is None
    s = score([], [])
    assert (s.matched, s.missed, s.unlabelled) == (0, 0, 0)


def test_declared_additions_only_on_corresponding_objects_and_nested_field_paths():
    a = {"items": [{"price": 1, "tag": "kept"}, {"tag": "old"}], "label": "before"}
    b = {"items": [{"price": 1, "tag": "new", "meta": 9}, {"tag": "old", "meta": 0}], "meta": 12}
    original = pair(run(json.dumps(a) + "\r\n"), run(json.dumps(b) + "\r\n"))
    normalized = normalize(original, None, announced_fields=("tag", "items.meta", "label"))
    assert value(normalized.old[0]["stdout"]) == a
    assert value(normalized.new[0]["stdout"]) == {
        "items": [{"price": 1, "tag": "new"}, {"tag": "old"}],
        "meta": 12,
    }
    assert normalized.reasons == ("CRLF 换行", "已声明的新字段 items.meta")
    assert original.new[0]["stdout"] == json.dumps(b) + "\r\n"
    finding = compare(None, Probe(Plan("t1"), [], {}), normalized)
    result = cards.as_dict(Card(finding, "example"))
    assert result["raw"]["new"] == original.new[0]
    assert result["normalization"] == list(normalized.reasons)


@pytest.mark.parametrize(
    "a,b",
    [
        ("first\r\n\r\nlast\r\n", "first\n\nlast\n"),
        ('"one\\r\\ntwo"\r\n', '"one\\ntwo"\n'),
        (r"{'x':'one\r\ntwo'}", "{'x': 'one\\ntwo'}"),
    ],
)
def test_normalizes_only_line_endings_in_text_and_serialized_text(a, b):
    normalized = normalize(pair(run(a), run(b)), None)
    assert normalized.reasons == ("CRLF 换行",)
    assert normalized.old == normalized.new


def test_real_whitespace_and_list_content_survive():
    p = Probe(Plan("method"), [], {})
    for a, b in [("a b", "a  b"), ("x=3", "x=4"), ('["a","bc"]', '["a","bd"]'), ("a\r\r\n", "a\n")]:
        normalized = normalize(pair(run(a), run(b)), None)
        assert compare(None, p, normalized).kind == "side_effect"
    chunks = pair(run('["a","bc"]'), run('["ab","c"]'))
    assert normalize(chunks, None, stream=True).reasons == ("流式分块边界",)
    assert compare(None, p, normalize(chunks, None, stream=False))


def test_new_field_promise_is_checked_before_declared_additions_are_removed():
    claim, probe = task("contains", {"approved": True})
    old = run('{"count": 1}')

    def assess(new):
        data = normalize(pair(old, run(new)), claim, announced_fields=("approved",))
        return compare(claim, probe, data)

    assert not assess('{"count": 1, "approved": true}')
    assert assess('{"count": 1, "approved": false}').kind == "not_fixed"
    assert assess('{"count": 2, "approved": true}').kind == "side_effect"


def test_unrelated_object_missing_a_method_of_the_same_name_is_not_filtered():
    raw = pair(run("", "AttributeError", "'Reader' object has no attribute 'open'"), run("ok"))
    assert normalize(raw, None, function="client.py:Handler.open")


@pytest.mark.parametrize(
    "exc,msg",
    [
        ("AttributeError", "'Handler' object has no attribute 'open'"),
        ("ImportError", "cannot import name 'open' from 'client'"),
        ("ModuleNotFoundError", "No module named 'srcpkg'"),
        ("ImportError", "Target unavailable in this revision"),
    ],
)
def test_missing_target_has_a_reason_but_a_dependency_failure_is_not_target_absence(exc, msg):
    raw = pair(run("", exc, msg), run('"ok"'))
    notes = []
    assert normalize(raw, None, function="src/srcpkg/a.py:Handler.open", reasons=notes) is None
    assert notes == ["旧版没有该函数"]
    if "Target unavailable" not in msg:
        changed = normalize(raw, None, function="other.py:Handler.close")
        assert changed and compare(None, Probe(Plan("t1"), [], {}), changed)


@pytest.mark.parametrize(
    "side,text",
    [
        ("旧版", run("", "PermissionError", "Blocked by local offline run: write")),
        ("旧版", run('"Error: Blocked by local offline run: subprocess.Popen"')),
        ("新版", run("Blocked by local offline run: socket.connect")),
    ],
)
def test_offline_guard_cannot_be_used_for_comparison(side, text):
    raw = pair(text, run("ok")) if side == "旧版" else pair(run("ok"), text)
    reasons = []
    assert normalize(raw, None, reasons=reasons) is None
    assert reasons == [side + "无结果（离线保护）"]
    assert compare(*task(), raw) is None


@pytest.mark.parametrize(
    "op,expected,bad,good",
    [
        ("equals", True, "1", "true"),
        ("equals", {"x": [1]}, '{"x":[false]}', '{"x":[1]}'),
        ("contains", "match", '"no"', '"one match here"'),
        ("contains", {"key": 2}, '{"key":0}', '{"other":0, "key":2}'),
        ("not_contains", "x", '"x"', '"y"'),
    ],
)
def test_fix_checks_content_on_changed_and_unchanged_results(op, expected, bad, good):
    claim, q = task(op, expected)
    assert not compare(claim, q, pair(run(bad), run(good)))
    for before in ("null", bad):
        p = replace(
            pair(run(before), run(bad)), observed="unchanged" if before != bad else "changed"
        )
        assert compare(claim, q, p).kind == "not_fixed"


def test_unchanged_claim_checks_and_errors():
    p = pair(run("same"), run("same"))
    assert compare(*task("no_error", None), p).kind == "not_fixed"
    assert compare(*task("unchanged", None, kind="unchanged"), p) is None
    assert (
        compare(*task("unchanged", None, kind="unchanged"), pair(run("same"), run("other"))).kind
        == "side_effect"
    )
    problem = run("", "ValueError", "wrong")
    assert compare(*task("no_error", None), pair(run("1"), problem)).kind == "not_fixed"
    assert compare(*task("not_contains", "warning"), pair(run("1"), problem)).kind == "not_fixed"
    c, q = task()
    with pytest.raises(ValueError, match="do not match"):
        compare(replace(c, id="other"), q, p)


def test_unstable_and_timeout_listed_separately_from_normalized_candidates():
    first = run("abc")
    other = run("xyz")
    raw = pair(first, other)
    values = [
        replace(raw, old=[first, other]),
        replace(raw, stable=False),
        replace(raw, observed="timeout"),
        pair(run("ab\r\n"), run("ab\n")),
        pair(run("Blocked by local offline run: write"), other),
    ]
    log = pipeline.Diagnostics()
    result = pipeline.review(
        [Probe(Plan("t1"), [], {})] * len(values),
        [replace(p, name=str(i)) for i, p in enumerate(values)],
        {"t1": "lib.py:f"},
        [],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    assert result == []
    assert [e["probe"] for e in log.unstable] == ["0", "1"]
    assert [e["reason"] for e in log.unavailable] == ["超时", "旧版无结果（离线保护）"]
    assert log.normalization[0]["reasons"] == ["CRLF 换行"]


def test_same_label_different_content_and_different_labels_same_content():
    probe = Probe(Plan("f"), [], {})
    assert compare(None, probe, replace(pair(run("a"), run("b")), observed="unchanged"))
    assert not compare(None, probe, replace(pair(run("a"), run("a")), observed="changed"))


def test_printed_literals_are_data_only(tmp_path):
    path = tmp_path / "marker"
    text = f"open({str(path)!r},'w')"
    assert value(text) == text
    assert not path.exists()
