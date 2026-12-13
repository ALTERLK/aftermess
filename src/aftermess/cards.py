"""Select representative findings and serialize reproducible evidence."""

import json
from dataclasses import asdict

from .compare import failed_entry
from .normalize import value
from .quality import call_name
from .schema import Card, Context, Finding


def _input(finding: Finding) -> dict:
    probe = finding.probe
    return {
        "target": probe.plan.target,
        "adapter": probe.plan.adapter,
        **({"entry": probe.plan.entry} if probe.plan.entry else {}),
        **{
            key: getattr(probe.plan, key)
            for key in ("env", "stubs", "watch")
            if getattr(probe.plan, key)
        },
        "receiver": probe.plan.receiver,
        "args": probe.args,
        "kwargs": probe.kwargs,
        "observe": probe.plan.observe,
    }


def _cause(finding: Finding, function: str = "") -> tuple:
    # Local aliases can resolve to the same function after a rename.
    call = call_name(finding.probe)
    group = (finding.kind, function or finding.probe.plan.target, call)
    if finding.group:
        return (*group, *finding.group)
    if finding.cause:
        return (finding.kind, "cause", finding.cause, call)
    if finding.claim:
        return (*group, "claim", finding.claim.id)
    pair = finding.evidence
    return (*group, "evidence", json.dumps([pair.old[0], pair.new[0]], sort_keys=True))


def _priority(finding: Finding) -> tuple:
    q = finding.probe
    returns = any(
        not run["exception"]
        and not run["timeout"]
        and not run["exit_code"]
        and not failed_entry(value(run["stdout"]), q.plan.adapter)
        for run in (finding.evidence.old[0], finding.evidence.new[0])
    )
    inputs = [*q.args, *q.kwargs.values(), *q.plan.env.values()]
    empty = not inputs or any(
        x is None or isinstance(x, (str, dict, list)) and not x for x in inputs
    )
    text = json.dumps(_input(finding), ensure_ascii=False, sort_keys=True)
    return (
        finding.presentation,
        -finding.priority,
        finding.claim is None,
        not returns,
        empty,
        finding.kind != "not_fixed",
        len(text),
        text,
        finding.evidence.name,
    )


def select(
    findings: list[Finding],
    limit: int = 3,
    *,
    ctx: Context | None = None,
    functions: dict[str, str] | None = None,
) -> list[Card]:
    """Keep one representative per cause, up to the requested limit and at most three."""
    names = dict(functions or {})
    if ctx:
        for target in ctx.targets:
            definition = target.new or target.old
            names[target.id] = f"{definition.file}:{target.function}"
    selected = []
    seen = set()
    has_presentation = False
    for finding in sorted(findings, key=_priority):
        if len(selected) >= min(3, limit):
            break
        cause = _cause(finding, names.get(finding.probe.plan.target, ""))
        if cause in seen or (finding.presentation and has_presentation):
            continue
        seen.add(cause)
        has_presentation |= finding.presentation
        target = finding.probe.plan.target
        description = "修复未覆盖" if finding.kind == "not_fixed" else "未说明的副作用"
        if finding.cause:
            description += " · " + finding.cause
        selected.append(Card(finding, description, names.get(target, target or "")))
    return selected


def as_dict(card: Card) -> dict:
    """Include the complete concrete input and one stable run from each side."""
    f = card.finding
    result = {
        "probe": f.evidence.name,
        "description": card.description,
        "kind": f.kind,
        "function": card.function,
        "quote": f.claim.quote if f.claim else None,
        "input": _input(f),
        "check": asdict(f.probe.plan.check) if f.probe.plan.check else None,
        "old": f.evidence.old[0],
        "new": f.evidence.new[0],
        "normalization": list(getattr(f.evidence, "reasons", ())),
        "support": f.support,
        "origin": f.probe.plan.origin,
    }
    if control := getattr(f.evidence, "type_control", ""):
        result["type_control"] = control
    if f.evidence.old[0]["timeout"]:
        result["missing_control"] = "旧版超时"
    raw = getattr(f.evidence, "original", None)
    if raw and result["normalization"]:
        result["raw"] = {"old": raw.old[0], "new": raw.new[0]}
    return result
