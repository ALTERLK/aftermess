from dataclasses import replace
from unittest.mock import Mock

import pytest

from aftermess import pipeline
from aftermess.schema import Finding, Pair


def test_pipeline_routes_claims_and_only_reviews_usable_observations(
    tmp_path, monkeypatch, offline, review_context
):
    quote = "Clean spaces."
    c = {
        "id": "k1",
        "quote": quote,
        "kind": "fix",
        "target": "t1",
        "scope": "text",
        "property": "trim",
    }
    seed = {
        "claim_id": "k1",
        "args": ["abc"],
        "mutations": [{"path": "args[0]", "op": "space"}],
        "check": {"op": "equals", "value": "abc"},
    }
    counter = {"claim_id": "k1", "args": [""], "check": {"op": "no_error"}}
    opts = offline(
        {"claims": [c], "announced_fields": ["debug"]},
        {"plans": [seed, counter, *[{"target": "t1", "args": [x]} for x in ("a", "b", "c")]]},
    )
    monkeypatch.setattr(pipeline.context, "collect", lambda *a: review_context)
    scripts = []
    run = {"stdout": "same", "exception": None, "message": None, "timeout": False, "exit_code": 0}

    def pairs(repo, old, new, paths, **kw):
        assert (old, new) == ("old", "new")
        assert all(p.is_file() for p in paths)
        scripts.extend(paths)
        outcomes = ["unchanged", "unstable", "timeout", "error", "changed", "unchanged"]
        return [
            Pair(p.name, [run] * 2, [run] * 2, o != "unstable", o, False, "", "")
            for p, o in zip(paths, outcomes, strict=True)
        ]

    monkeypatch.setattr(pipeline.runner, "run_pair", pairs)
    normalize = Mock(side_effect=lambda pair, claim, **kw: None if pair.name == "p004.py" else pair)
    compare = Mock(side_effect=[None, None, None])
    result = pipeline.audit(
        tmp_path, "before", "after", quote, normalize=normalize, compare=compare, **opts
    )
    assert result == []
    assert [call.args[0].name for call in normalize.call_args_list] == [
        "p001.py",
        "p004.py",
        "p005.py",
        "p006.py",
    ]
    assert all(call.kwargs["announced_fields"] == ("debug",) for call in normalize.call_args_list)
    assert [call.args[1].args for call in compare.call_args_list] == [["abc"], ["b"], ["c"]]
    assert compare.call_args_list[0].args[0].quote == quote
    assert compare.call_args_list[-1].args[0] is None
    assert scripts and not any(p.exists() for p in scripts)


def test_real_runner_with_fake_review_and_cached_requests(box, offline):
    before = box.commit("def clean(s): return s\n", "Before")
    after = box.commit("def clean(s): return s.strip()\n", "After")
    opts = offline(
        {"claims": [], "announced_fields": []},
        {"plans": [{"target": "t1", "args": [" x "]}, {"target": "t1", "args": ["y"]}]},
    )

    def first_only(claim, probe, pair):
        if probe.args == [" x "]:
            return Finding("side_effect", probe, pair, None, "test")
        return None

    result = pipeline.audit(
        box.repo,
        before,
        after,
        "No promises.",
        normalize=lambda p, c, **kw: p,
        compare=first_only,
        **opts,
    )
    assert len(result) == 1
    pair = result[0].finding.evidence
    assert pair.old[0]["stdout"].strip() == '" x "' and pair.new[0]["stdout"].strip() == '"x"'
    assert pair.stable and pair.observed == "changed"
    assert opts["provider"].call_count == 2
    assert box.worktrees().count(b"worktree ") == 1


def test_no_targets_requires_no_provider_or_execution(
    monkeypatch, offline, tmp_path, review_context
):
    monkeypatch.setattr(
        pipeline.context, "collect", lambda *args: replace(review_context, targets=())
    )
    opts = offline()
    assert not pipeline.audit(tmp_path, "a", "b", "text", **opts)
    opts["provider"].assert_not_called()


def test_unimplemented_review_is_not_silently_treated_as_no_findings(
    monkeypatch, offline, tmp_path, review_context
):
    monkeypatch.setattr(pipeline.context, "collect", lambda *a: review_context)
    monkeypatch.setattr(
        pipeline.runner,
        "run_pair",
        lambda *args, **kw: [
            Pair(f"p{i:03d}.py", [], [], True, "unchanged", False, "", "") for i in [1, 2]
        ],
    )
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [x]} for x in [1, 2]]})
    with pytest.raises(NotImplementedError, match="Everett"):
        pipeline.audit(tmp_path, "before", "after", "test", **opts)
