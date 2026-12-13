"""Plan claim-driven examples and ordinary uses of every changed target."""

import ast
import json
import re
import textwrap
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path

from . import (
    boundaries,
    branches,
    entrypoints,
    fix_inputs,
    model,
    mutate,
    replay,
    resources,
    scenarios,
)
from .schema import Check, Claim, Context, Plan, Probe, Target, parse_plans, plan_rows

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


def _coverage(
    plans: list[Plan],
    claims: list[Claim],
    targets: set[str],
    *,
    lost_variants: set[str] | None = None,
) -> None:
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
        if lost_variants and c.id in lost_variants and c.id not in seeds:
            continue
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
    include_side_effects: bool = False,
) -> list[Plan]:
    """Require coverage for review. A diagnostic run may collect errors alongside valid plans."""
    targets = {t.id for t in ctx.targets}
    for claim in claims:
        if claim.target not in targets:
            raise ValueError(f"Unknown target: {claim.target}")
    functions = ctx.planning_targets
    if not include_side_effects:
        existing = {t.id for t in ctx.targets if t.old}
        claims = [c for c in claims if c.kind == "fix" and c.target in existing]
        if not claims:
            return []
        requested = {c.target for c in claims}
        functions = tuple(t for t in ctx.targets if t.id in requested)
    plans = []
    for batch, linked in _batches(functions, claims):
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
                include_side_effects=include_side_effects,
            )
        )
    plans = [replace(p, target=ctx.aliases.get(p.target, p.target)) for p in plans]
    extra = list(branches.plan(ctx, claims, provider=provider, cache_dir=cache_dir, issues=issues))
    projected = replay.legacy(ctx, [*plans, *extra])

    def route(p):
        return scenarios.shared_argument(ctx, entrypoints.route(ctx, p, issues))

    routed = [route(p) for p in (*plans, *extra, *projected)]
    local = list(_local(ctx, plans, claims, include_side_effects))
    if not include_side_effects:
        local.extend(scenarios.file_variants(ctx, routed))
        local = fix_inputs.bind(
            ctx, claims, local, provider=provider, cache_dir=cache_dir, issues=issues
        )
    # A literal replay takes precedence over a synthesized ordinary input.
    routed = [*(route(p) for p in local), *routed]
    unique = {}
    allowed = {c.id for c in claims}
    for p in (
        *routed,
        *mutate.header_variants(routed),
        *mutate.multiline_variants(routed),
        *(scenarios.file_variants(ctx, routed) if include_side_effects else ()),
        *forwarding_variants(ctx, claims, routed),
    ):
        if not include_side_effects and p.claim_id not in allowed:
            continue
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


def _local(ctx, plans, claims, include_side_effects):
    seeds = plans
    if not include_side_effects:
        targets = {c.target for c in claims}
        ctx = replace(
            ctx,
            replays=tuple(p for p in ctx.replays if p.target in targets),
            boundaries=tuple(b for b in ctx.boundaries if b.target in targets),
        )
        # Keep the setup and other arguments, but never assume a check still
        # applies after changing a value at a boundary.
        seeds = [replace(p, claim_id=None, check=None, mutations=()) for p in plans]
    examples = [*ctx.replays, *replay.legacy(ctx), *replay.recover(ctx, plans)]
    yield from examples
    yield from boundaries.plans(ctx, [*examples, *seeds])
    for p in ctx.replays:
        yield from mutate.containers(p)


def forwarded_to(ctx, source, field):
    """Follow unambiguous named arguments to a shared method, up to two calls."""
    seen = set()
    watch = None
    for _ in range(2):
        try:
            tree = ast.parse(textwrap.dedent(source))
        except SyntaxError:
            break
        names = set()
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            for kw in call.keywords:
                if kw.arg != field:
                    continue
                terms = kw.value.values if isinstance(kw.value, ast.BoolOp) else [kw.value]
                if any(
                    (isinstance(v, ast.Attribute) and v.attr == field)
                    or (isinstance(v, ast.Name) and v.id == field)
                    for v in terms
                ):
                    names.add(call.func.attr)
        matches = [
            (r, m)
            for r in ctx.resources
            for m in names
            if m in r.methods
            and re.search(r"(?:^|,)\s*" + re.escape(field) + r"\s*(?=[:=,]|$)", r.methods[m])
        ]
        if len(matches) != 1:
            break
        owner, method = matches[0]
        if (owner.id, method) in seen:
            break
        seen.add((owner.id, method))
        watch = {"class": owner.id, "method": method, "parameters": [field]}
        nested = next(
            (
                t.new
                for t in ctx.targets
                if t.new and t.new.file == owner.file and t.function == owner.name + "." + method
            ),
            None,
        )
        if not nested:
            break
        source = nested.source
    return watch


def _action_queues(ctx):
    """Try one ordinary reply and a short exchange for unary actions in the public schema."""
    yield {}
    clients = [s.id for s in ctx.services if s.kind == "chat"]
    if len(clients) != 1:
        return
    unary = [(name, keys[0]) for name, keys in ctx.actions.items() if len(keys) == 1]
    for name, key in unary[:2]:
        turn = {"content": "offline", "tools": [{"name": name, "arguments": {key: "sample"}}]}
        yield {clients[0]: [{"return": turn}, {"return": "offline"}]}


def forwarding_variants(ctx, claims, plans):
    """Hold a quoted input fixed across two real requests differing in one other field."""
    samples = defaultdict(list)
    for p in plans:
        if p.adapter != "http" or p.stubs or p.watch or p.receiver or p.kwargs:
            continue
        for req in p.args:
            if isinstance(req, dict) and isinstance(req.get("json"), dict):
                samples[p.target].append((p, req))
    tested = set()
    for c in claims:
        if c.kind != "fix" or c.target not in samples:
            continue
        definition = next((t.new for t in ctx.targets if t.id == c.target), None)
        if not definition:
            continue
        for p, req in samples[c.target]:
            data = req["json"]
            for field, val in data.items():
                if (
                    not field.isidentifier()
                    or field.startswith("_")
                    or not re.search(r"(?<!\w)" + re.escape(field) + r"(?!\w)", c.quote)
                    or type(val) not in (int, str, bool, float)
                    or (p.target, field) in tested
                ):
                    continue
                watch = forwarded_to(ctx, definition.source, field)
                if not watch:
                    continue
                for other, alt in samples[c.target]:
                    right = alt["json"]
                    if (
                        other.entry != p.entry
                        or other.env != p.env
                        or {k: v for k, v in req.items() if k not in ("select", "json")}
                        != {k: v for k, v in alt.items() if k not in ("select", "json")}
                        or right.keys() != data.keys()
                        or right[field] != val
                        or type(right[field]) is not type(val)
                        or sum(data[k] != right[k] for k in data) != 1
                    ):
                        continue
                    tested.add((p.target, field))
                    for queue in _action_queues(ctx):
                        for request in (req, alt):
                            yield replace(
                                p,
                                claim_id=c.id,
                                check=Check("contains", {field: val}),
                                watch=watch,
                                args=[request],
                                stubs=queue,
                                observe="return",
                                mutations=(),
                                decision="",
                                origin="forward:" + field,
                            )
                    break


def _batch(
    claims: list[Claim],
    functions: tuple[Target, ...],
    *,
    provider: model.Provider | None,
    cache_dir: Path,
    issues: list[dict] | None = None,
    entries=(),
    catalog=None,
    include_side_effects: bool,
) -> list[Plan]:
    data = model.request_json(
        model.prompt("generate" if include_side_effects else "generate_fixes"),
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
    ordinary = targets if include_side_effects else set()
    plans = []
    lost_variants = set()
    for raw in plan_rows(data, issues):
        try:
            (item,) = parse_plans({"plans": [raw]}, claims=claims, targets=targets, issues=issues)
            seed = mutate.expand(item, issues=issues)[0].plan
            if seed.claim_id and item.mutations and not seed.mutations:
                lost_variants.add(seed.claim_id)
        except ValueError as exc:
            if issues is None:
                raise
            issues.append({"stage": "plan", "error": str(exc), "plan": raw})
        else:
            if include_side_effects or seed.claim_id:
                plans.append(seed)
    if issues is None:
        _coverage(plans, claims, ordinary, lost_variants=lost_variants)
    else:
        try:
            _coverage(plans, claims, ordinary)
        except ValueError as exc:
            issues.append({"stage": "coverage", "error": str(exc), "targets": sorted(targets)})
    return plans
