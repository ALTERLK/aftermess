"""Plan claim-driven examples and ordinary uses of every changed target."""

import json
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path

from . import boundaries, branches, entrypoints, model, mutate, replay, resources
from .schema import Claim, Context, Plan, Probe, Target, parse_plans, plan_rows

# Bound response size when a single commit touches many definitions.
_BATCH_SIZE = 8
_CLAIMS_PER_BATCH = 4


def _function(t: Target) -> dict:
    return {
        "id": t.id,
        "function": t.function,
        "old_source": t.old.source if t.old else None,
        "new_source": t.new.source if t.new else None,
        "call_sites": [asdict(c) for c in t.call_sites],
        "tests": [asdict(c) for c in t.tests],
    }


def _key(p: Probe) -> str:
    return json.dumps(
        [
            p.plan.adapter,
            p.plan.entry,
            p.plan.stubs,
            p.plan.env,
            p.plan.watch,
            p.plan.receiver,
            p.args,
            p.kwargs,
        ],
        sort_keys=True,
        allow_nan=False,
    )


def _coverage(plans: list[Plan], claims: list[Claim], targets: set[str]) -> None:
    ordinary = defaultdict(set)
    seeds = {}
    counters = defaultdict(set)
    for p in plans:
        probes = mutate.expand(p)
        key = _key(probes[0])
        if p.claim_id is None:
            if p.mutations or p.check:
                raise ValueError("Ordinary inputs must have no check or mutations")
            group = ordinary[p.target]
        elif p.mutations:
            if p.claim_id in seeds or len(probes) < 2:
                raise ValueError(f"Expected one seed with distinct variants for {p.claim_id}")
            seeds[p.claim_id] = {_key(probe) for probe in probes}
            continue
        else:
            group = counters[p.claim_id]
        if key in group:
            raise ValueError(f"Duplicate input for {p.claim_id or p.target}")
        group.add(key)
    missing = sorted(t for t in targets if not 2 <= len(ordinary[t]) <= 3)
    if missing:
        raise ValueError(f"Expected 2–3 ordinary inputs for {', '.join(missing)}")
    for c in claims:
        examples = counters[c.id]
        if c.id not in seeds or not 1 <= len(examples) <= 2 or examples & seeds[c.id]:
            raise ValueError(f"Expected a seed, variants and distinct counterexamples for {c.id}")


def _batches(functions, claims):
    """Bound the response when many atomic commitments point at the same API."""
    by_target = defaultdict(list)
    for claim in claims:
        by_target[claim.target].append(claim)
    batch = []
    linked = []
    for t in functions:
        refs = by_target[t.id]
        if batch and (len(batch) >= _BATCH_SIZE or len(linked) + len(refs) > _CLAIMS_PER_BATCH):
            yield tuple(batch), linked
            batch, linked = [], []
        while len(refs) > _CLAIMS_PER_BATCH:
            yield (t,), refs[:_CLAIMS_PER_BATCH]
            refs = refs[_CLAIMS_PER_BATCH:]
        batch.append(t)
        linked.extend(refs)
    if batch:
        yield tuple(batch), linked


def plan(
    claims: list[Claim],
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
    issues: list[dict] | None = None,
) -> list[Plan]:
    """Require coverage for review. A diagnostic run may collect errors alongside valid plans."""
    targets = {t.id for t in ctx.targets}
    for claim in claims:
        if claim.target not in targets:
            raise ValueError(f"Unknown target: {claim.target}")
    plans = []
    for batch, linked in _batches(ctx.planning_targets, claims):
        ids = {t.id for t in batch}
        plans.extend(
            _batch(
                linked,
                batch,
                provider=provider,
                cache_dir=cache_dir,
                issues=issues,
                entries=entrypoints.describe(ctx.entries, ids),
                catalog=resources.describe(ctx, batch),
            )
        )
    plans = [replace(p, target=ctx.aliases.get(p.target, p.target)) for p in plans]
    # A literal replay takes precedence over a synthesized ordinary input.
    local = [*ctx.replays, *replay.legacy(ctx), *replay.recover(ctx, plans)]
    bounds = boundaries.plans(ctx, [*local, *plans])
    extra = list(branches.plan(ctx, claims, provider=provider, cache_dir=cache_dir, issues=issues))
    projected = replay.legacy(ctx, [*plans, *extra])
    unique = {}
    containers = [m for p in ctx.replays for m in mutate.containers(p)]
    for p in (*local, *bounds, *containers, *plans, *extra, *projected):
        p = entrypoints.route(ctx, p, issues)
        key = json.dumps(
            [
                p.target,
                p.claim_id,
                p.adapter,
                p.entry,
                p.env,
                p.stubs,
                p.watch,
                p.receiver,
                p.args,
                p.kwargs,
                p.observe,
                [asdict(m) for m in p.mutations],
                asdict(p.check) if p.check else None,
            ],
            sort_keys=True,
            allow_nan=False,
        )
        unique.setdefault(key, mutate.scenario(p))
    return list(unique.values())


def _batch(
    claims: list[Claim],
    functions: tuple[Target, ...],
    *,
    provider: model.Provider | None,
    cache_dir: Path,
    issues: list[dict] | None = None,
    entries=(),
    catalog=None,
) -> list[Plan]:
    data = model.request_json(
        model.prompt("generate"),
        {
            "claims": [asdict(c) for c in claims],
            "functions": [_function(t) for t in functions],
            "adapters": ["direct", "sequence", "cli", "http", "public", "scenario"],
            "catalog": catalog,
            "entries": entries,
        },
        provider=provider,
        cache_dir=cache_dir,
    )
    targets = {t.id for t in functions}
    if issues is None:
        plans = parse_plans(data, claims=claims, targets=targets)
        _coverage(plans, claims, targets)
        return plans

    plans = []
    for raw in plan_rows(data, issues):
        try:
            (item,) = parse_plans({"plans": [raw]}, claims=claims, targets=targets)
            mutate.expand(item)
        except ValueError as exc:
            issues.append({"stage": "plan", "error": str(exc), "plan": raw})
        else:
            plans.append(item)
    try:
        _coverage(plans, claims, targets)
    except ValueError as exc:
        issues.append({"stage": "coverage", "error": str(exc), "targets": sorted(targets)})
    return plans
