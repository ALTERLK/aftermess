"""Resolve repairs to callable inputs without consulting observations or scores."""

import re
from collections import defaultdict
from dataclasses import replace

from . import branches, generate, recordings
from .schema import Claim, Context, Target


def function(target: Target) -> str:
    return f"{(target.new or target.old).file}:{target.function}"


def restrict(ctx: Context, imports: list[dict], failures: list[dict]) -> Context:
    """A broken wrapper does not make every function it calls unavailable."""
    errors = defaultdict(list)
    for row in imports:
        if not row["ok"]:
            side = "旧版" if row["side"] == "old" else "新版"
            reason = row["reason"]
            if "timeout_kind" in row:
                elapsed = row["elapsed_seconds"]
                reason += f"，模块用时 {elapsed:g} 秒"
                if row["timeout_kind"] == "budget":
                    reason += f"，整例预检已用 {row['preflight_seconds']:g} 秒，预算耗尽"
            errors[row["file"]].append(f"{side} {row['module']}（{reason}）")
    if not errors:
        return ctx

    def usable(key, name, files):
        reasons = [msg for file in dict.fromkeys(files) for msg in errors.get(file, ())]
        if reasons:
            failures.append(
                dict(target=key, function=name, status="无法评估", reason="、".join(reasons))
            )
        return not reasons

    targets = tuple(
        t for t in ctx.targets if usable(t.id, function(t), [d.file for d in (t.old, t.new) if d])
    )
    ids = {t.id for t in targets}
    entries = tuple(
        replace(e, targets=tuple(k for k in e.targets if k in ids))
        for e in ctx.entries
        if usable(e.id, e.id, [e.file]) and ids.intersection(e.targets)
    )
    blocked = {f["target"] for f in failures}
    aliases = {k: v for k, v in ctx.aliases.items() if v in ids}
    return replace(
        ctx,
        targets=targets,
        changes=tuple(t for t in ctx.changes if aliases.get(t.id, t.id) in ids)
        if ctx.changes is not None
        else None,
        aliases=aliases,
        entries=entries,
        replays=tuple(p for p in ctx.replays if p.target in ids and p.entry not in blocked),
        boundaries=tuple(b for b in ctx.boundaries if b.target in ids),
        resources=tuple(r for r in ctx.resources if r.file not in errors),
    )


def _callers(target, targets, parents):
    """Follow directed calls through new helpers, stopping at shared definitions."""
    pending = [target]
    seen = set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        t = targets[key]
        if t.old and t.new:
            yield t
        else:
            pending.extend(sorted(parents.get(key, ()), reverse=True))


_COMMON = frozenset(
    "from that with when will this into then have should before after instead longer "
    "error input returns value".split()
)


def _terms(text):
    return set(re.findall(r"\w{4,}", text.casefold())) - _COMMON


def _related(old, current, heading):
    """Both quotes have already been validated against the same explanation."""
    if old.quote == current.quote:
        return True
    left, right = (" ".join(s.quote.split()).casefold() for s in (old, current))
    # A single correction may now have separate anchors for each clause.
    short, long = sorted((left, right), key=len)
    if (len(_terms(short)) >= 2 or re.search(r"[\u4e00-\u9fff]{5,}", short)) and re.search(
        r"(?<![a-z0-9_])" + re.escape(short) + r"(?![a-z0-9_])", long
    ):
        return True
    # A summary may name a broader set of inputs than a worked example in the body.
    return (old.quote in heading or current.quote in heading) and len(
        _terms(old.scope) & _terms(current.scope)
    ) >= 2


def _forwarded(ctx, entry, target, claim, probe):
    """Require the same observed parameter downstream of both definitions."""
    p = probe.plan
    if not p.watch or not p.check or not isinstance(p.check.value, dict):
        return False
    if not any(e.id == p.entry and entry.id in e.targets for e in ctx.entries):
        return False
    for name in p.watch.get("parameters", ()):
        if not isinstance(name, str) or not name.isidentifier() or name not in p.check.value:
            continue
        if not re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", claim.quote):
            continue
        if not any(
            isinstance(a, dict)
            and isinstance(a.get("json"), dict)
            and name in a["json"]
            and a["json"][name] == p.check.value[name]
            for a in probe.args
        ):
            continue
        if all(
            t.new and generate.forwarded_to(ctx, t.new.source, name) == p.watch
            for t in (entry, target)
        ):
            return True
    return False


def _history(batches):
    for batch in batches:
        claims = {c.id: c for c in batch.claims if c.kind == "fix"}
        for probe in batch.probes:
            previous = claims.get(probe.plan.claim_id)
            if previous:
                yield (
                    previous,
                    batch.functions.get(previous.target),
                    batch.functions[probe.plan.target],
                    probe,
                )


def resolve(ctx: Context, text: str, fixes: list[Claim], batches, log):
    """Keep fresh requests separate from repairs routed through shared callers."""
    targets = {t.id: t for t in ctx.targets}
    names = {function(t): t for t in ctx.targets if t.old and t.new}
    parents = branches.links(ctx)[1] if any(not targets[c.target].old for c in fixes) else {}
    history = list(_history(batches))
    heading = text.lstrip().partition("\n")[0]
    direct, routed = [], []
    for claim in fixes:
        target = targets[claim.target]
        source = function(target)
        callers = list(_callers(target.id, targets, parents)) if not target.old else []
        routes = {function(t): t for t in callers}
        matches = {}
        for past, origin, name, probe in history:
            if not origin or name not in names:
                continue
            if origin == source:
                if target.old and past.quote == claim.quote:
                    continue  # Already authorized by exact anchor.
                if not _related(past, claim, heading):
                    continue
                if target.old and name == source:
                    reason = "同一修复的不同引句"
                elif name in routes:
                    reason = "历史输入通过共同调用方到达新增函数"
                else:
                    continue
            elif (
                target.old
                and origin == name
                and past.quote == claim.quote
                and _forwarded(ctx, names[name], target, claim, probe)
            ):
                reason = "同一参数转发至相同观测点"
            else:
                continue
            link = dict(
                claim_id=claim.id,
                quote=past.quote,
                source=origin,
                function=name,
                reason=reason,
            )
            key = (origin, past.quote, name, reason)
            match = matches.setdefault(key, {**link, "inputs": []})
            match["inputs"].append(recordings.input_id(probe, name, past))
        linked = list(matches.values())
        log.fix_links.extend(linked)
        if target.old:
            direct.append(claim)
            continue
        # A new public API with no prior use is outside the two-version contract.
        # A private helper, a verified historical input or a real caller example
        # gives us an existing way into the behavior.
        caller = next((routes[a["function"]] for a in linked), None)
        if not caller:
            caller = next(
                (
                    t
                    for t in callers
                    if target.function.split(".")[-1].startswith("_")
                    or any(s.revision == ctx.old for s in (*t.call_sites, *t.tests))
                    or any(t.id in e.targets for e in ctx.entries)
                ),
                None,
            )
        if caller:
            mapped = replace(claim, target=caller.id)
            if not linked:
                routed.append(mapped)
            else:
                direct.append(mapped)
            log.routed_claims.append(
                dict(
                    claim_id=claim.id, source=source, function=function(caller), reused=bool(linked)
                )
            )
        else:
            log.exclude(claim, source, "超出范围", "旧版没有该函数")
    return direct, routed
