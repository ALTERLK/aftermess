import json
from dataclasses import replace

import pytest

from aftermess import claims

ROW = {
    "id": "k1",
    "target": "t1",
    "quote": "Case stays.\r\nSpaces go.",
    "kind": "fix",
    "scope": "words",
    "property": "no padding",
}


def test_verbatim_only_warns_and_keeps_announced_fields(offline, review_context, caplog):
    opts = offline(
        {
            "claims": [
                ROW,
                {**ROW, "id": "k2", "quote": "Case stays.\nSpaces go."},
                {**ROW, "id": "k3", "quote": "spaces go."},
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
