"""Extract claims that can be traced to verbatim statements in an explanation."""

import logging
from dataclasses import replace
from pathlib import Path

from . import model
from .schema import Claim, Context, parse_announced_fields, parse_claims

logger = logging.getLogger(__name__)


def extract_with_fields(
    text: str,
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
) -> tuple[list[Claim], tuple[str, ...]]:
    """Extract both promises and announced fields with a single cached request."""
    if not ctx.planning_targets or not text.strip():
        return [], ()
    targets = []
    for t in ctx.planning_targets:
        definition = t.new or t.old
        targets.append(
            {
                "id": t.id,
                "function": t.function,
                "file": definition.file,
                "signature": definition.signature,
            }
        )
    raw = model.request_json(
        model.prompt("claims"),
        {"explanation": text, "targets": targets},
        provider=provider,
        cache_dir=cache_dir,
    )
    fields = parse_announced_fields(raw)
    rows = raw.get("claims")
    if not isinstance(rows, list):
        raise ValueError("claims must be a list")
    kept = []
    for row in rows:
        quote = row.get("quote") if isinstance(row, dict) else None
        if not isinstance(quote, str) or not quote.strip() or quote not in text:
            logger.warning(
                "Dropped claim %r: quote not found verbatim in explanation",
                row.get("id") if isinstance(row, dict) else None,
            )
            continue
        kept.append(row)
    claims = parse_claims({"claims": kept}, explanation=text, targets={t["id"] for t in targets})
    claims = [replace(c, target=ctx.aliases.get(c.target, c.target)) for c in claims]
    return claims, fields


def extract(
    text: str,
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
) -> list[Claim]:
    """Return validated claims only, retaining their original quotations."""
    return extract_with_fields(text, ctx, provider=provider, cache_dir=cache_dir)[0]
