"""Run a review from committed source and an explanation, without reading case labels."""

import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from . import adapters, cards, claims, context, generate, model, mutate, runner
from . import compare as comparison
from . import normalize as normalization
from .schema import Card, Claim, Finding, Pair, Probe

logger = logging.getLogger(__name__)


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
) -> list[Card]:
    """Generate data-only probes and hand stable observations to the supplied reviewers."""
    ctx = context.collect(repo, old, new)
    for file in ctx.skipped:
        logger.warning("Skipped unparseable file %s", file)
    if not ctx.targets:
        return []
    extracted, fields = claims.extract_with_fields(
        explanation, ctx, provider=provider, cache_dir=cache_dir
    )
    promises = {c.id: c for c in extracted}
    plans = generate.plan(extracted, ctx, provider=provider, cache_dir=cache_dir)
    probes = [p for plan in plans for p in mutate.expand(plan)]
    with TemporaryDirectory(prefix="probes-") as folder:
        scripts = []
        for index, probe in enumerate(probes, start=1):
            path = Path(folder) / f"p{index:03d}.py"
            path.write_bytes(adapters.render(probe, ctx).encode())
            scripts.append(path)
        pairs = runner.run_pair(
            repo, ctx.old, ctx.new, scripts, python=python, worktrees_dir=worktrees_dir
        )

    findings = []
    for probe, path, pair in zip(probes, scripts, pairs, strict=True):
        if pair.name != path.name:
            raise ValueError("Probe and result order disagree")
        if not pair.stable or pair.observed in ("unstable", "timeout"):
            continue
        claim = promises.get(probe.plan.claim_id)
        normalized = normalize(pair, claim, announced_fields=fields)
        if normalized is not None:
            result = compare(claim, probe, normalized)
            if result is not None:
                findings.append(result)
    return cards.select(findings, ctx=ctx)
