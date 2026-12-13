"""Extract independently testable commitments anchored in the original explanation."""

import logging
import re
from dataclasses import replace
from pathlib import Path

from . import model
from .schema import Claim, Context, parse_announced_fields, parse_claims

logger = logging.getLogger(__name__)

# These cues ask for a second reading. They never establish a claim on their own.
_REPAIR_CUE = re.compile(
    r"\b(?:fix(?:es|ed|ing)?|(?:repair|prevent|avoid|address)(?:s|es|ed|ing)?|"
    r"(?:resolv|eliminat|mitigat)(?:e|es|ed|ing)|guard(?:s|ed|ing)? against|no longer|"
    r"bug(?:s|fix)?|(?:\w*error|failure|exception|crash|timeout|deadlock)s?|"
    r"(?:evit|preven|correg|corrig|resolv|elimin)\w*)\b|"
    r"修复|修正|纠正|解决|避免|防止|消除|不再|异常|报错|崩溃|故障|超时",
    re.I,
)

# Respect soft wraps, identifiers, decimal points and inline literals. Never
# rewrite a fragment: its offsets address the original explanation, including CRLF.
_SPLIT = re.compile(
    r'(?P<literal>\([^()\r\n]*(?:\r?\n[ \t]++[^()\r\n]*)*\)|（[^（）\r\n]*）|`{3}.*?`{3}|`[^`\r\n]*`|"(?:[^"\\\r\n]|\\.)*"'
    r"|(?<!\w)\'(?:[^\'\\\r\n]|\\.)*\'|https?://[^\s]+)"
    r"|(?P<bullet>^[ \t]*(?:[-*+•●]|\d+[.)、]|#{1,6})[ \t]+)"
    r"|(?P<gap>\r?\n[ \t]*\r?\n)"
    r"|(?P<end>[。！？;；]+|[!?]+(?=\s|$)|(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)\.(?=\s|$))"
    r"|(?P<link>\b(?:and|but|whereas|while|yet|also)\b(?!,)|并且|而且|同时|但是|以及|(?<=[\u4e00-\u9fff])(?<![合兼归吞一不])(?:并|且))"
    r"|(?P<comma>，|,(?=\s+(?:then|which|so|otherwise|when|[a-z]{4,}s\b)))",
    re.M | re.I | re.S,
)


def clauses(text: str) -> list[dict]:
    """Number verbatim anchors. A single anchor can still express several behaviors."""
    items = []
    start = 0

    def add(stop):
        raw = text[start:stop]
        part = raw.strip()
        if part and any(c.isalnum() for c in part):
            items.append(
                {
                    "id": f"s{len(items) + 1}",
                    "start": start + len(raw) - len(raw.lstrip()),
                    "text": part,
                }
            )

    for match in _SPLIT.finditer(text):
        kind = match.lastgroup
        if kind == "literal":
            continue
        if kind in ("bullet", "gap"):
            add(match.start())
            start = match.end()
        elif kind in ("comma", "link"):
            # A coordinating word belongs to the next clause. Do not produce
            # orphan connectors between adjacent delimiters.
            prefix = text[start : match.start()].strip()
            if not prefix or kind == "link" and match[0].isascii() and len(prefix.split()) < 2:
                continue
            add(match.end() if kind == "comma" else match.start())
            start = match.end() if kind == "comma" else match.start()
        else:
            add(match.end())
            start = match.end()
    add(len(text))
    return items


def _read(raw, text, anchors, target_ids):
    data = raw.copy()
    skipped = data.pop("non_behavior", None)
    fields = parse_announced_fields(data)
    rows = data.get("claims")
    if not isinstance(rows, list):
        raise ValueError("claims must be a list")
    if skipped is not None and (
        not isinstance(skipped, list) or not all(isinstance(i, str) for i in skipped)
    ):
        raise ValueError("non_behavior must be a list of clause ids")
    kept = []
    covered = set(skipped or ())
    merged = set()
    for row in rows:
        quote = row.get("quote") if isinstance(row, dict) else None
        if not isinstance(quote, str) or not quote.strip() or quote not in text:
            logger.warning(
                "Dropped claim %r: quote not found verbatim in explanation",
                row.get("id") if isinstance(row, dict) else None,
            )
            continue
        anchored = [i for i, item in anchors.items() if quote.strip() in item["text"]]
        if not anchored:
            start = text.index(quote)
            end = start + len(quote)
            merged.update(
                i
                for i, v in anchors.items()
                if v["start"] < end and start < v["start"] + len(v["text"])
            )
            logger.warning(
                "Dropped merged claim %r: quote crosses clause boundaries", row.get("id")
            )
            continue
        current = row.copy()
        source = current.pop("clause", None)
        if source is not None and source not in anchored:
            logger.warning("Reassigned quotation in %r to its exact clause", row.get("id"))
        covered.add(source if source in anchored else anchored[0])
        kept.append(current)
    parsed = parse_claims({"claims": kept}, explanation=text, targets=target_ids)
    explicit = (
        len(anchors) > 1
        or skipped is not None
        or any(isinstance(row, dict) and "clause" in row for row in rows)
    )
    missing = anchors.keys() - covered if explicit else set()
    return parsed, fields, (missing | merged) - covered


def extract_with_fields(
    text: str,
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
    include_side_effects: bool = False,
    issues: list[dict] | None = None,
) -> tuple[list[Claim], tuple[str, ...]]:
    """Ask for explicit corrections by default, using a separate prompt and cache key."""
    definitions = ctx.planning_targets if include_side_effects else ctx.targets
    if not definitions or not text.strip():
        return [], ()
    targets = []
    for t in definitions:
        definition = t.new or t.old
        targets.append(
            {
                "id": t.id,
                "function": t.function,
                "file": definition.file,
                "signature": definition.signature,
            }
        )
    anchors = {i["id"]: i for i in clauses(text)}
    if not anchors:
        return [], ()
    target_ids = {t["id"] for t in targets}
    result = []
    ids = set()
    fields = {}
    seen = set()
    prompt = model.prompt("claims" if include_side_effects else "fixes")
    recheck = set()
    # A clause may first be unaccounted for, then explicitly skipped on follow-up.
    # Each kind of follow-up is allowed at most once per clause.
    for attempt in range(3):
        task = prompt + model.prompt("recheck_fixes") if recheck else prompt
        try:
            raw = model.request_json(
                task,
                {
                    "explanation": text,
                    "targets": targets,
                    "clauses": list(anchors.values()),
                    **({"retry_uncovered": True} if attempt else {}),
                },
                provider=provider,
                cache_dir=cache_dir,
            )
        except model.CacheMiss:
            if not recheck or not result or issues is None:
                raise
            issues.append(dict(stage="cache", request="extraction", clauses=sorted(anchors)))
            return result, tuple(fields)
        current, added, pending = _read(raw, text, anchors, target_ids)
        fields.update(dict.fromkeys(added))
        for c in current:
            if not include_side_effects and c.kind != "fix":
                continue
            target = ctx.aliases.get(c.target, c.target)
            identity = (c.quote, c.kind, target, c.scope, c.property)
            if identity in seen:
                continue
            seen.add(identity)
            key = c.id
            while key in ids:
                key = "r" + key
            result.append(replace(c, id=key, target=target))
            ids.add(key)
        if not raw["claims"]:
            pending -= recheck
        retry = set()
        if not include_side_effects:
            retry = {
                key
                for key in raw.get("non_behavior") or ()
                if key in anchors
                and key not in recheck
                and _REPAIR_CUE.search(anchors[key]["text"])
                and not any(c.kind == "fix" and c.quote in anchors[key]["text"] for c in current)
            }
        if retry and issues is not None:
            issues.append(dict(stage="recheck", clauses=sorted(retry)))
        if attempt and pending:
            logger.warning("Unaccounted clauses after follow-up: %s", ", ".join(sorted(pending)))
            if retry and issues is not None:
                issues.append(
                    dict(stage="extraction", error="说明分句未核对完", clauses=sorted(pending))
                )
        remaining = retry if attempt else pending | retry
        if not remaining:
            break
        anchors = {i: v for i, v in anchors.items() if i in remaining}
        recheck = retry
    if not include_side_effects and issues is not None:
        if pending:
            issues.append(
                {"stage": "extraction", "error": "说明分句未核对完", "clauses": sorted(pending)}
            )
        elif not current and raw["claims"]:
            issues.append({"stage": "extraction", "error": "承诺原句未通过校验"})
    return result, tuple(fields)


def extract(
    text: str,
    ctx: Context,
    *,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
    include_side_effects: bool = False,
) -> list[Claim]:
    """Return validated claims only, retaining their original quotations."""
    return extract_with_fields(
        text, ctx, provider=provider, cache_dir=cache_dir, include_side_effects=include_side_effects
    )[0]
