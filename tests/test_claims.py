import json
from dataclasses import replace

import pytest

from aftermess import claims

ROW = {
    "id": "k1",
    "target": "t1",
    "quote": "Trailing spaces\r\nare removed.",
    "kind": "fix",
    "scope": "words",
    "property": "no padding",
}


def test_verbatim_only_warns_and_keeps_announced_fields(offline, review_context, caplog):
    opts = offline(
        {
            "claims": [
                ROW,
                {**ROW, "id": "k2", "quote": "Trailing spaces\nare removed."},
                {**ROW, "id": "k3", "quote": "trailing spaces"},
                {"id": "k4", "quote": " "},
                {"id": "k5"},
            ],
            "announced_fields": ["info.new"],
        }
    )
    text = "说明\n" + ROW["quote"]
    kept, fields = claims.extract_with_fields(text, review_context, **opts)
    assert fields == ("info.new",)
    assert [c.quote for c in kept] == [ROW["quote"]]
    assert all(k in caplog.text for k in ("k2", "k3", "k4", "k5"))
    assert "k1" not in caplog.text
    assert claims.extract(text, review_context, **opts) == kept
    opts["provider"].assert_called_once()
    messages = opts["provider"].call_args.args[2]["messages"]
    assert json.loads(messages[1]["content"]) == {
        "explanation": text,
        "clauses": [{"id": "s1", "start": 0, "text": text}],
        "targets": [
            {"id": "t1", "file": "src/example.py", "function": "clean", "signature": "clean(x)"}
        ],
    }


def test_empty_context_or_text_sends_no_request(offline, review_context):
    opts = offline()
    assert not claims.extract("empty", replace(review_context, targets=()), **opts)
    assert not claims.extract("  ", review_context, **opts)
    opts["provider"].assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        {"claims": {}},
        {"claims": [{**ROW, "target": "t2"}]},
        {"claims": [ROW, ROW]},
        {"claims": [{**ROW, "script": "not data"}]},
    ],
)
def test_other_validation_errors_are_explicit(response, offline, review_context):
    with pytest.raises(ValueError):
        claims.extract(ROW["quote"], review_context, **offline(response))


def test_clause_offsets_keep_soft_wraps_numbered_items_and_literals():
    text = '1. Accept v1.2 and render "ok; and ready".\r\n- Keep a\r\n  wrapped sentence.\r\n- 清除空格，同时保留标点；省略空行。'
    rows = claims.clauses(text)
    assert [r["text"] for r in rows] == [
        "Accept v1.2",
        'and render "ok; and ready".',
        "Keep a\r\n  wrapped sentence.",
        "清除空格，",
        "同时保留标点；",
        "省略空行。",
    ]
    assert len(set(r["id"] for r in rows)) == len(rows)
    for r in rows:
        assert text[r["start"] : r["start"] + len(r["text"])] == r["text"]


def test_each_behavior_has_its_own_property_even_within_one_clause(offline, review_context):
    text = "- Pad missing cells and keep existing values.\n- Accept both formats."
    rows = [
        {**ROW, "id": "a", "clause": "s1", "quote": "Pad missing cells", "property": "pad"},
        {
            **ROW,
            "id": "b",
            "clause": "s2",
            "kind": "unchanged",
            "quote": "keep existing values",
            "property": "keep",
        },
        {
            **ROW,
            "id": "c",
            "clause": "s3",
            "quote": "Accept both formats.",
            "scope": "short",
            "property": "accept",
        },
        {
            **ROW,
            "id": "d",
            "clause": "s3",
            "quote": "Accept both formats.",
            "scope": "long",
            "property": "accept",
        },
    ]
    opts = offline({"claims": rows, "non_behavior": []})
    result = claims.extract(text, review_context, include_side_effects=True, **opts)
    assert [(c.id, c.property) for c in result] == [
        ("a", "pad"),
        ("b", "keep"),
        ("c", "accept"),
        ("d", "accept"),
    ]
    assert all(c.quote in text for c in result)
    opts["provider"].assert_called_once()


def test_follow_up_requests_only_uncovered_clauses_and_never_fabricates(
    offline, review_context, caplog
):
    text = "Preserve order; trim leading spaces. Ignore blanks.\n\nNotes"
    mixed = {**ROW, "quote": "Preserve order; trim leading spaces."}
    complete = {**ROW, "id": "k2", "quote": "Ignore blanks.", "clause": "s3"}
    opts = offline(
        {"claims": [mixed, complete], "announced_fields": ["info"], "non_behavior": ["s4"]},
        {
            "claims": [
                {
                    **ROW,
                    "id": "k2",
                    "kind": "unchanged",
                    "quote": "Preserve order;",
                    "clause": "s1",
                },
                {**ROW, "id": "other", "quote": "invented", "clause": "s2"},
            ],
            "announced_fields": ["info", "count"],
            "non_behavior": [],
        },
    )
    result, fields = claims.extract_with_fields(
        text, review_context, include_side_effects=True, **opts
    )
    assert {c.quote for c in result} == {"Preserve order;", "Ignore blanks."}
    assert len({c.id for c in result}) == 2
    assert fields == ("info", "count") and "s2" in caplog.text
    assert "Dropped merged" in caplog.text and "other" in caplog.text
    assert opts["provider"].call_count == 2
    payload = json.loads(opts["provider"].call_args.args[2]["messages"][1]["content"])
    assert [row["id"] for row in payload["clauses"]] == ["s1", "s2"]
    assert claims.extract(text, review_context, include_side_effects=True, **opts) == result
    assert opts["provider"].call_count == 2


def test_retry_when_the_initial_quote_combines_every_clause(offline, review_context):
    text = "Strip whitespace; respect case."
    opts = offline(
        {"claims": [{**ROW, "quote": text}]},
        {
            "claims": [
                {**ROW, "quote": "Strip whitespace;", "clause": "s1"},
                {**ROW, "quote": "respect case.", "clause": "s2", "id": "c2", "kind": "unchanged"},
            ]
        },
    )
    assert [
        c.quote for c in claims.extract(text, review_context, include_side_effects=True, **opts)
    ] == [
        "Strip whitespace;",
        "respect case.",
    ]
    assert opts["provider"].call_count == 2
    assert json.loads(opts["provider"].call_args.args[2]["messages"][1]["content"])[
        "retry_uncovered"
    ]


def test_skip_non_behaviors_without_extra_request(offline, review_context):
    opts = offline({"claims": [], "non_behavior": ["s1", "s2"]})
    assert not claims.extract("- housekeeping\n- notes", review_context, **opts)
    opts["provider"].assert_called_once()


@pytest.mark.parametrize(
    "phrase",
    [
        "Avoid losing a pending batch.",
        "Prevent duplicate receipts.",
        "Fix counting a blank line.",
        "消除空表导出时的异常。",
    ],
)
def test_recheck_only_flagged_clauses_once_with_original_quote(phrase, offline, review_context):
    text = "- Internal cleanup\n- " + phrase
    opts = offline(
        {"claims": [], "non_behavior": ["s1", "s2"]},
        {"claims": [{**ROW, "quote": phrase, "clause": "s2"}]},
    )
    issues = []
    found, _ = claims.extract_with_fields(text, review_context, issues=issues, **opts)
    assert [f.quote for f in found] == [phrase]
    assert issues == [{"stage": "recheck", "clauses": ["s2"]}]
    first, second = opts["provider"].call_args_list
    follow = second.args[2]["messages"]
    assert first.args[2]["messages"][0] != follow[0]
    assert json.loads(follow[1]["content"])["clauses"] == [claims.clauses(text)[1]]
    assert claims.extract(text, review_context, **opts) == found
    assert opts["provider"].call_count == 2


def test_recheck_cannot_turn_a_keyword_into_a_claim(offline, review_context):
    rejected = {"claims": [], "non_behavior": ["s1"]}
    text = "Document a way to avoid errors."
    opts = offline(rejected, rejected)
    assert not claims.extract(text, review_context, **opts)
    assert opts["provider"].call_count == 2
    opts = offline(rejected)
    assert not claims.extract(text, review_context, include_side_effects=True, **opts)
    opts["provider"].assert_called_once()


def test_newly_skipped_clause_gets_one_recheck_without_repeating_other_clauses(
    offline, review_context
):
    text = "Fix count. Prevent loss."
    first = {**ROW, "quote": "Fix count.", "clause": "s1"}
    second = {**ROW, "quote": "Prevent loss.", "clause": "s2"}
    opts = offline(
        {"claims": [first], "non_behavior": []},
        {"claims": [], "non_behavior": ["s2"]},
        {"claims": [second]},
    )
    found = claims.extract(text, review_context, **opts)
    assert [c.quote for c in found] == ["Fix count.", "Prevent loss."]
    assert len({c.id for c in found}) == 2
    assert opts["provider"].call_count == 3
    for call in opts["provider"].call_args_list[1:]:
        assert json.loads(call.args[2]["messages"][1]["content"])["clauses"] == [
            claims.clauses(text)[1]
        ]


def test_offline_recheck_miss_keeps_independent_validated_repairs(offline, review_context):
    text = "Fix count. Prevent loss."
    known = {**ROW, "quote": "Fix count.", "clause": "s1"}
    opts = offline({"claims": [known], "non_behavior": ["s2"]})
    opts["provider"].side_effect = [*opts["provider"].side_effect, claims.model.CacheMiss()]
    issues = []
    found, _ = claims.extract_with_fields(text, review_context, issues=issues, **opts)
    assert [c.quote for c in found] == ["Fix count."]
    assert issues[-1] == {"stage": "cache", "request": "extraction", "clauses": ["s2"]}
