"""Run a review from committed source and an explanation, without reading case labels."""

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from . import adapters, cards, claims, context, generate, model, mutate, runner
from . import compare as comparison
from . import normalize as normalization
from .schema import Card, Claim, Context, Finding, Pair, Plan, Probe

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanReport:
    """Unfiltered evidence, grouped under the plan that produced each concrete probe."""

    old: str
    new: str
    claims: list[Claim]
    announced_fields: tuple[str, ...]
    plans: list[dict]
    issues: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _report(
    ctx: Context,
    extracted: list[Claim],
    fields: tuple[str, ...],
    plans: list[Plan],
    probes: list[tuple[int, Probe]],
    pairs: list[Pair],
    issues: list[dict],
) -> PlanReport:
    targets = {t.id: t for t in ctx.targets}
    rows = []
    for plan in plans:
        target = targets[plan.target]
        rows.append(
            {
                **asdict(plan),
                "function": target.function,
                "file": (target.new or target.old).file,
                "probes": [],
            }
        )
    for (index, probe), pair in zip(probes, pairs, strict=True):
        rows[index]["probes"].append(
            {
                "args": probe.args,
                "kwargs": probe.kwargs,
                "mutation": asdict(probe.mutation) if probe.mutation else None,
                "result": asdict(pair),
            }
        )
    return PlanReport(ctx.old, ctx.new, extracted, fields, rows, issues)


def audit(
    repo: Path,
    old: str,
    new: str,
    explanation: str,
    *,
    normalize: Callable[..., Pair | None] = normalization.normalize,
    compare: Callable[[Claim | None, Probe, Pair], Finding | None] = comparison.compare,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
    python: str | Path | None = None,
    worktrees_dir: Path | None = None,
    plan_only: bool = False,
) -> list[Card] | PlanReport:
    """Run both revisions, then return raw evidence or review the stable observations."""
    ctx = context.collect(repo, old, new)
    for file in ctx.skipped:
        logger.warning("Skipped unparseable file %s", file)
    if not ctx.targets:
        return PlanReport(ctx.old, ctx.new, [], (), []) if plan_only else []
    extracted, fields = claims.extract_with_fields(
        explanation, ctx, provider=provider, cache_dir=cache_dir
    )
    issues = []
    plans = generate.plan(
        extracted, ctx, provider=provider, cache_dir=cache_dir, issues=issues if plan_only else None
    )
    probes = []
    with TemporaryDirectory(prefix="probes-") as folder:
        scripts = []
        for index, plan in enumerate(plans):
            for probe in mutate.expand(plan):
                try:
                    script = adapters.render(probe, ctx)
                except ValueError as exc:
                    if not plan_only:
                        raise
                    issues.append({"stage": "render", "error": str(exc), "probe": asdict(probe)})
                    continue
                path = Path(folder) / f"p{len(scripts) + 1:03d}.py"
                path.write_bytes(script.encode())
                scripts.append(path)
                probes.append((index, probe))
        pairs = runner.run_pair(
            repo, ctx.old, ctx.new, scripts, python=python, worktrees_dir=worktrees_dir
        )

    for path, pair in zip(scripts, pairs, strict=True):
        if pair.name != path.name:
            raise ValueError("Probe and result order disagree")
    if plan_only:
        return _report(ctx, extracted, fields, plans, probes, pairs, issues)

    promises = {c.id: c for c in extracted}
    findings = []
    for (_, probe), pair in zip(probes, pairs, strict=True):
        if not pair.stable or pair.observed in ("unstable", "timeout"):
            continue
        claim = promises.get(probe.plan.claim_id)
        normalized = normalize(pair, claim, announced_fields=fields)
        if normalized is not None:
            result = compare(claim, probe, normalized)
            if result is not None:
                findings.append(result)
    return cards.select(findings, ctx=ctx)
