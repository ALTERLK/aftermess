"""Select representative findings and serialize reproducible evidence."""

import json
from dataclasses import asdict

from .compare import _failed_entry
from .normalize import value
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


def _call_name(finding: Finding) -> tuple:
    """A dispatcher may use a single method to expose several named operations."""
    q = finding.probe
    names = []
    if q.plan.entry:
        names.append(q.plan.entry)
    steps = (
        q.args
        if q.plan.adapter in {"sequence", "scenario", "http"}
        else [{"args": q.args, "kwargs": q.kwargs}]
    )
    for step in steps:
        if not isinstance(step, dict):
            continue
        args = step.get("args", [])
        method = step.get("method")
        if isinstance(method, str):
            names.append((method, step.get("path", "").partition("?")[0]))
        if len(args) >= 2 and isinstance(args[0], str) and args[0].isidentifier():
            names.append(args[0])
        for name, v in step.get("kwargs", {}).items():
            if (
                name in {"name", "operation", "method", "command", "action"}
                and isinstance(v, str)
                and v.isidentifier()
            ):
                names.append((name, v))
    return tuple(dict.fromkeys(names))


def _cause(finding: Finding, function: str = "") -> tuple:
    # Local aliases can resolve to the same function after a rename.
    call = _call_name(finding)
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
        and not _failed_entry(value(run["stdout"]), q.plan.adapter)
        for run in (finding.evidence.old[0], finding.evidence.new[0])
    )
    inputs = [*q.args, *q.kwargs.values(), *q.plan.env.values()]
    empty = not inputs or any(
        x is None or isinstance(x, (str, dict, list)) and not x for x in inputs
    )
    text = json.dumps(_input(finding), ensure_ascii=False, sort_keys=True)
    return (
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
    for finding in sorted(findings, key=_priority):
        if len(selected) >= min(3, limit):
            break
        cause = _cause(finding, names.get(finding.probe.plan.target, ""))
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
    raw = getattr(f.evidence, "original", None)
    if raw and result["normalization"]:
        result["raw"] = {"old": raw.old[0], "new": raw.new[0]}
    return result
