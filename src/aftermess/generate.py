"""Plan claim-driven examples and ordinary uses of every changed target."""

import json
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from . import model, mutate
from .schema import Claim, Context, Plan, Probe, Target, parse_plans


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
    return json.dumps([p.plan.receiver, p.args, p.kwargs], sort_keys=True, allow_nan=False)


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


def plan(
    claims: list[Claim],
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
) -> list[Plan]:
    """Request data-only plans. Do not silently accept missing target or claim coverage."""
    if not ctx.targets:
        return []
    data = model.request_json(
        model.prompt("generate"),
        {
            "claims": [asdict(c) for c in claims],
            "functions": [_function(t) for t in ctx.targets],
            "adapters": ["direct", "mock", "sequence"],
        },
        provider=provider,
        cache_dir=cache_dir,
    )
    targets = {t.id for t in ctx.targets}
    plans = parse_plans(data, claims=claims, targets=targets)
    _coverage(plans, claims, targets)
    return plans
