"""Check reuse decisions with invented functions and no result-dependent selection."""

import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from aftermess import generate, model, pipeline, recordings, regression, repair_scope, runner
from aftermess.schema import (
    CallSite,
    Check,
    Claim,
    Definition,
    Entry,
    Pair,
    Plan,
    Probe,
    Resource,
    Target,
)


def fix(target="t1", quote="Normalize mixed punctuation", scope="mixed punctuation"):
    return Claim("a", quote, "fix", target, scope, "normalizes punctuation")


def batch(claim, ctx, *plans):
    functions = {t.id: repair_scope.function(t) for t in ctx.targets}
    probes = [Probe(replace(p, claim_id=claim.id), p.args, p.kwargs) for p in plans]
    # The resolver and filter must not look at the observations.
    return recordings.Batch(probes, [None] * len(probes), functions, [claim], ())


def resolve(ctx, fresh, prior):
    log = pipeline.Diagnostics()
    text = prior.claims[0].quote + "\n\n" + fresh.quote
    active, extra = repair_scope.resolve(ctx, text, [fresh], [prior], log)
    filtered = recordings.for_fixes(prior, active + extra, prior.functions, log.fix_links)
    return log, filtered.probes


@pytest.mark.parametrize(
    "quote,scope,authorized",
    [
        ("Normalize mixed punctuation and line breaks", "spaces", True),
        ("Keep both punctuation marks", "letters with mixed punctuation", True),
        ("Handle one mark", "punctuation outside a name", False),
        ("Normalize mixed punctuation_extra", "unrelated", False),
        ("Return the requested size", "sizes", False),
    ],
)
def test_distinct_verbatim_quotes_need_matching_scope_or_anchored_fragment(
    review_context, quote, scope, authorized
):
    prior = batch(fix(), review_context, Plan("t1", args=["..."]))
    log, probes = resolve(review_context, fix(quote=quote, scope=scope), prior)
    assert bool(probes) == bool(log.fix_links) == authorized


def shared(ctx):
    old = ctx.targets[0]
    definition = Definition("src/example.py", 5, "_inner(x)", "def _inner(x): return x")
    enclosing = Definition("src/example.py", 4, "_outer(x)", "def _outer(x): return _inner(x)")
    caller = replace(old, new=replace(old.new, source="def clean(x): return _outer(x)"))
    helper = Target(
        "t2", "_inner", None, definition, (CallSite("new", definition.file, 4, "_inner(x)"),)
    )
    wrapper = Target(
        "t3", "_outer", None, enclosing, (CallSite("new", definition.file, 2, "_outer(x)"),)
    )
    return replace(ctx, targets=(caller, helper, wrapper))


def test_helper_reuses_only_the_two_sided_entry(review_context):
    ctx = shared(review_context)
    prior = batch(fix("t2"), ctx, Plan("t1"), Plan("t3"), Plan("t2"))
    log, probes = resolve(ctx, fix("t2"), prior)
    assert [p.plan.target for p in probes] == ["t1"]
    assert log.routed_claims[0]["reused"]
    assert not log.excluded_claims


def test_recovered_route_survives_a_plan_round_trip_without_fresh_requests(
    review_context, simulated_checkout, offline, monkeypatch, tmp_path
):
    ctx = shared(review_context)
    monkeypatch.setattr(pipeline.context, "collect", lambda *args: ctx)
    old = fix("t2", "Normalize mixed punctuation in existing titles")
    current = fix("t2")
    opts = offline({"claims": [asdict(current)]})
    seed = Plan("t1", old.id, args=["."], check=Check("no_error"))
    run = dict(stdout="1", exception=None, message=None, exit_code=0, timeout=False)
    row = Pair(
        "p001.py",
        python_version="3",
        python_executable="python",
        **runner.summarize([run] * 2, [run] * 2),
    )
    previous = pipeline.PlanReport(
        "old",
        "new",
        [old],
        (),
        [
            {
                **asdict(seed),
                "file": "src/example.py",
                "function": "clean",
                "probes": [dict(args=["."], kwargs={}, mutation=None, result=asdict(row))],
            }
        ],
        claim_functions={"t2": "src/example.py:_inner"},
    )
    file = tmp_path / "previous.json"
    file.write_bytes(json.dumps(previous.as_dict()).encode())
    raw = pipeline.audit(
        tmp_path, "old", "new", old.quote, include_plans=(file,), plan_only=True, **opts
    ).as_dict()
    assert raw["fix_links"][0]["source"].endswith(":_inner") and not raw["plans"]
    log = pipeline.Diagnostics()
    assert not regression._recorded(
        json.loads(json.dumps(raw)), {"parent": "old", "commit": "new"}, old.quote, log
    )
    assert log.comparable_count == 1
    assert log.probe_sets["prior1"]["retained"] == 1
    opts["provider"].assert_called_once()


def test_cold_helper_routes_through_nested_shared_entry(
    review_context, simulated_checkout, offline, monkeypatch, tmp_path
):
    ctx = shared(review_context)
    monkeypatch.setattr(pipeline.context, "collect", lambda *args: ctx)
    opts = offline({"claims": [asdict(fix("t2"))]}, {"plans": []}, {"plans": []})
    raw = pipeline.audit(tmp_path, "old", "new", fix().quote, plan_only=True, **opts).as_dict()
    assert raw["claims"] == [asdict(fix("t1"))]
    assert raw["routed_claims"] == [
        dict(
            claim_id="a",
            source="src/example.py:_inner",
            function="src/example.py:clean",
            reused=False,
        )
    ]
    log = pipeline.Diagnostics()
    assert not regression._recorded(raw, {"parent": "old", "commit": "new"}, fix().quote, log)
    assert log.status == "未覆盖" and log.routed_claims == raw["routed_claims"]


def test_same_quote_cannot_authorize_unchecked_forwarding(review_context):
    first = review_context.targets[0]
    sender = replace(
        first, new=replace(first.new, source="def clean(x): return out.write(limit=x.limit)")
    )
    body = replace(first.new, line=10, source="def send(limit): return out.write(limit=limit)")
    recipient = Target("t2", "send", body, body)
    http = Entry("http", "api.py", "app", ("t1",))
    ctx = replace(
        review_context,
        targets=(sender, recipient),
        entries=(http,),
        resources=(Resource("Output", "sink.py", "Output", "", {"write": "limit"}),),
    )
    original = fix(quote="Honor the limit on writes")
    request = Plan(
        "t1",
        adapter="http",
        entry=http.id,
        args=[{"json": {"limit": 7}}],
        watch={"class": "Output", "method": "write", "parameters": ["limit"]},
        check=Check("contains", {"limit": 7}),
    )
    items = [
        request,
        replace(request, watch=None),
        replace(request, entry=None),
        replace(request, args=[{"json": {"size": 7}}]),
        replace(request, check=Check("contains", {"limit": 8})),
    ]
    prior = batch(original, ctx, *items)
    log, probes = resolve(ctx, replace(original, target="t2"), prior)
    assert len(log.fix_links) == 1
    assert probes == prior.probes[:1]


def test_unavailable_entry_blocks_only_its_own_probes(review_context):
    wrapper = Entry("cli", "launch.py", "", ("t1",))
    direct = Plan("t1", args=["x"])
    via = replace(direct, adapter="cli", entry=wrapper.id)
    ctx = replace(review_context, entries=(wrapper,), replays=(via, direct))
    log = pipeline.Diagnostics()
    reduced = repair_scope.restrict(
        ctx,
        [dict(side="old", file=wrapper.file, module="launch", ok=False, reason="ImportError")],
        log.unavailable_targets,
    )
    assert reduced.targets == ctx.targets and reduced.replays == (direct,) and not reduced.entries
    prior = batch(fix(), ctx, via, direct)
    assert recordings.available(prior, log.unavailable_targets).probes == prior.probes[1:]


def test_offline_miss_never_means_out_of_scope(tmp_path, offline, simulated_checkout, monkeypatch):
    opts = offline()
    opts["provider"].side_effect = model.CacheMiss
    log = pipeline.Diagnostics()
    assert not pipeline.audit(tmp_path, "old", "new", fix().quote, diagnostics=log, **opts)
    assert log.status == "未覆盖" and "缓存" in log.reason
    opts = offline({"claims": [asdict(fix())]})
    monkeypatch.setattr(generate, "plan", Mock(side_effect=model.CacheMiss))
    log = pipeline.Diagnostics()
    assert not pipeline.audit(tmp_path, "old", "new", fix().quote, diagnostics=log, **opts)
    assert log.status == "未覆盖" and "缓存" in log.reason
