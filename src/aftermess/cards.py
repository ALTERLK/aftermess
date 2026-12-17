"""Select representative findings and serialize reproducible evidence."""

import json
from dataclasses import asdict

from .schema import Card, Context, Finding


def _input(finding: Finding) -> dict:
    probe = finding.probe
    return {
        "target": probe.plan.target,
        "adapter": probe.plan.adapter,
        "receiver": probe.plan.receiver,
        "args": probe.args,
        "kwargs": probe.kwargs,
        "observe": probe.plan.observe,
    }


def _cause(finding: Finding) -> tuple:
    group = (finding.kind, finding.probe.plan.target)
    if finding.cause:
        return (finding.kind, "cause", finding.cause)
    if finding.claim:
        return (*group, "claim", finding.claim.id)
    pair = finding.evidence
    return (*group, "evidence", json.dumps([pair.old[0], pair.new[0]], sort_keys=True))


def _priority(finding: Finding) -> tuple:
    # Prefer a missed promise, then the shortest reproducible representative.
    text = json.dumps(_input(finding), ensure_ascii=False, sort_keys=True)
    return (finding.kind != "not_fixed", len(text), text, finding.evidence.name)


def select(findings: list[Finding], limit: int = 3, *, ctx: Context | None = None) -> list[Card]:
    """Keep one representative per cause, up to the requested limit and at most three."""
    names = {}
    if ctx:
        for target in ctx.targets:
            definition = target.new or target.old
            names[target.id] = f"{definition.file}:{target.function}"
    selected = []
    seen = set()
    for finding in sorted(findings, key=_priority):
        if len(selected) >= min(3, limit):
            break
        cause = _cause(finding)
        if cause in seen:
            continue
        seen.add(cause)
        target = finding.probe.plan.target
        description = "修复未覆盖" if finding.kind == "not_fixed" else "未说明的副作用"
        if finding.cause:
            description += " · " + finding.cause
        selected.append(Card(finding, description, names.get(target, target or "")))
    return selected


def as_dict(card: Card) -> dict:
    """Include the complete concrete input and one stable run from each side."""
    f = card.finding
    return {
        "description": card.description,
        "kind": f.kind,
        "function": card.function,
        "quote": f.claim.quote if f.claim else None,
        "input": _input(f),
        "check": asdict(f.probe.plan.check) if f.probe.plan.check else None,
        "old": f.evidence.old[0],
        "new": f.evidence.new[0],
    }
