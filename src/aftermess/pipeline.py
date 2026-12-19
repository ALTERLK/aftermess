"""Run a review from committed source and an explanation, without reading case labels."""

import logging
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    adapters,
    budget,
    cards,
    claims,
    context,
    evidence,
    generate,
    model,
    mutate,
    recordings,
    repair_scope,
    runner,
    signatures,
)
from . import compare as comparison
from . import normalize as normalization
from .schema import Card, Claim, Context, Finding, Pair, Plan, Probe

logger = logging.getLogger(__name__)
EXCLUDED = ("无法评估", "超出范围")


def _counts(issues):
    counts = {
        key: sum(i["stage"] == stage for i in issues)
        for key, stage in (
            ("signature_rejected_count", "signature"),
            ("signature_repaired_count", "repair"),
        )
    }
    skipped = [item for item in issues if item["stage"] == "budget"]
    if skipped:
        counts["budget_skipped_count"] = len(skipped)
        counts["budget_skipped_variants"] = sum(i["mutation"] is not None for i in skipped)
    return counts if any(counts.values()) else {}


@dataclass
class Diagnostics:
    """Evidence for the reviewer, including probes that never became cards."""

    issues: list[dict] = field(default_factory=list)
    normalization: list[dict] = field(default_factory=list)
    unavailable: list[dict] = field(default_factory=list)
    unevaluable: list[dict] = field(default_factory=list)
    unstable: list[dict] = field(default_factory=list)
    partial_checks: list[dict] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    probe_sets: dict = field(default_factory=dict)
    imports: list[dict] = field(default_factory=list)
    version_queries: list[dict] = field(default_factory=list)
    excluded_claims: list[dict] = field(default_factory=list)
    unavailable_targets: list[dict] = field(default_factory=list)
    fix_links: list[dict] = field(default_factory=list)
    routed_claims: list[dict] = field(default_factory=list)
    comparable_count: int = 0
    status: str = ""
    reason: str = ""

    def exclude(self, claim, function, status, reason):
        self.excluded_claims.append(
            dict(claim=asdict(claim), function=function, status=status, reason=reason)
        )

    def outcome(self, selected: list[Card]) -> dict:
        result = {"status": self.status or ("有卡" if selected else "已检查无卡")}
        if self.reason:
            result["reason"] = self.reason
        return result

    def finish(self, selected: list[Card], comparable: int) -> None:
        self.comparable_count = comparable
        if comparable:
            self.status = "有卡" if selected else "已检查无卡"
            return
        reasons = Counter(
            item["reason"].removeprefix("无法评估：")
            for group in (self.unevaluable, self.unavailable, self.unstable)
            for item in group
        )
        # Only a common environment failure across all executed probes can
        # exclude a reviewed case. Rejected plans never reached either revision.
        environment_only = (
            bool(self.unevaluable)
            and not self.unavailable
            and not self.unstable
            and len(reasons) == 1
            and next(iter(reasons)) in {"导入失败", "缺少系统库", "缺少配置"}
        )
        for item in self.issues:
            if item["stage"] in ("signature", "render"):
                reasons["签名无法绑定" if item["stage"] == "signature" else "探测未生成"] += 1
            elif item["stage"] == "planning":
                reasons[item["error"]] += 1
            elif item["stage"] == "budget":
                reasons["预算不足未执行"] += 1
            elif item["stage"] == "cache":
                reasons["缺少离线缓存"] += 1
        self.status = "无法评估" if environment_only else "未覆盖"
        self.reason = "、".join(f"{why} {n} 条" for why, n in reasons.items()) or "没有可比较的探测"

    def as_dict(self) -> dict:
        data = {k: v for k, v in vars(self).items() if v and k not in ("status", "reason")}
        data.update(_counts(self.issues))
        if self.unevaluable:
            data["unevaluable_count"] = len(self.unevaluable)
        return data


@dataclass(frozen=True)
class PlanReport:
    """Unfiltered evidence, grouped under the plan that produced each concrete probe."""

    old: str
    new: str
    claims: list[Claim]
    announced_fields: tuple[str, ...]
    plans: list[dict]
    issues: list[dict] = field(default_factory=list)
    included: list[dict] = field(default_factory=list)
    imports: list[dict] = field(default_factory=list)
    status: str = ""
    reason: str = ""
    scope: str = "fixes"
    excluded_claims: list[dict] = field(default_factory=list)
    claim_functions: dict[str, str] = field(default_factory=dict)
    unavailable_targets: list[dict] = field(default_factory=list)
    fix_links: list[dict] = field(default_factory=list)
    routed_claims: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = asdict(self)
        data.update(_counts(self.issues))
        for key in (
            "included",
            "imports",
            "status",
            "reason",
            "excluded_claims",
            "claim_functions",
            "unavailable_targets",
            "fix_links",
            "routed_claims",
        ):
            if not data[key]:
                del data[key]
        return data


def _report(
    ctx: Context,
    extracted: list[Claim],
    fields: tuple[str, ...],
    plans: list[Plan],
    probes: list[tuple[int, Probe]],
    pairs: list[Pair],
    log: Diagnostics,
    included: list[dict],
    include_side_effects: bool,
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
                **({"type_mismatch": True} if probe.type_mismatch else {}),
                "result": asdict(pair),
            }
        )
    return PlanReport(
        ctx.old,
        ctx.new,
        extracted,
        fields,
        rows,
        log.issues,
        included,
        log.imports,
        log.status,
        log.reason,
        "all" if include_side_effects else "fixes",
        log.excluded_claims,
        {
            t.id: repair_scope.function(t)
            for t in ctx.targets
            if any(c.target == t.id for c in extracted)
        },
        log.unavailable_targets,
        log.fix_links,
        log.routed_claims,
    )


def _preflight(repo, ctx, log, python, worktrees_dir, limits, schedule):
    """Check every module before requesting even the first claim."""
    if not ctx.targets:
        if ctx.skipped:
            log.status, log.reason = "无法评估", "无法解析 " + "、".join(ctx.skipped)
        else:
            log.status, log.reason = "超出范围", "没有可检查的 Python 函数改动"
        return ctx
    remaining = budget.remaining(schedule.deadline)
    if not remaining:
        log.status, log.reason = "未覆盖", "导入前单例预算耗尽"
        return ctx
    try:
        log.imports = runner.preflight(
            repo,
            ctx,
            python=python,
            worktrees_dir=worktrees_dir,
            limits=replace(limits, budget=min(remaining, limits.budget)),
            timings=schedule.imports,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.status, log.reason = "无法评估", f"导入预检失败（{type(exc).__name__}）{exc}"
        return ctx
    available = repair_scope.restrict(ctx, log.imports, log.unavailable_targets)
    if not available.targets:
        log.status = "无法评估"
        errors = dict.fromkeys(item["reason"] for item in log.unavailable_targets)
        log.reason = "导入预检失败 " + "、".join(errors)
    return available


def _available_claims(extracted, log):
    blocked = {row["target"]: row for row in log.unavailable_targets}
    active = []
    for claim in extracted:
        if problem := blocked.get(claim.target):
            log.exclude(claim, problem["function"], "无法评估", problem["reason"])
        else:
            active.append(claim)
    return active


def _no_fixes(log):
    if errors := [i["error"] for i in log.issues if i["stage"] == "extraction"]:
        log.status, log.reason = "未覆盖", "、".join(errors)
    elif any(e["status"] == "无法评估" for e in log.excluded_claims):
        log.status, log.reason = "未覆盖", "可导入目标没有可检查的修复承诺，另有目标导入失败"
    else:
        log.status = "超出范围"
        log.reason = (
            "修复承诺对应的目标在旧版均不存在" if log.excluded_claims else "说明中没有修复承诺"
        )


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
    import_limits: runner.ImportLimits = runner.DEFAULT_IMPORT_LIMITS,
    plan_only: bool = False,
    include_side_effects: bool = False,
    include_plans: tuple[Path, ...] = (),
    case_id: str | None = None,
    diagnostics: Diagnostics | None = None,
) -> list[Card] | PlanReport:
    """Run both revisions, then return raw evidence or review the stable observations."""
    schedule = budget.Schedule()
    original = context.collect(repo, old, new)
    log = diagnostics if diagnostics is not None else Diagnostics()
    for file in original.skipped:
        logger.warning("Skipped unparseable file %s", file)
    ctx = _preflight(repo, original, log, python, worktrees_dir, import_limits, schedule)
    provider = model.until(provider, schedule.deadline)
    extracted, routed, fields = [], [], ()
    if log.status not in EXCLUDED:
        # Map the complete explanation first, so a broken target's promise
        # cannot be silently assigned to a healthy neighbor.
        try:
            extracted, fields = claims.extract_with_fields(
                explanation,
                original,
                provider=provider,
                cache_dir=cache_dir,
                include_side_effects=include_side_effects,
                issues=log.issues,
            )
        except budget.Exhausted:
            log.status, log.reason = "未覆盖", "抽取承诺时单例预算耗尽"
        except model.CacheMiss:
            log.issues.append({"stage": "cache", "request": "extraction"})
            log.status, log.reason = "未覆盖", "缺少承诺抽取的离线缓存"
        extracted = _available_claims(extracted, log)
    if not log.status:
        included = recordings.select(include_plans, ctx.old, ctx.new, case_id)
        prior, _ = recordings.previous(included, ctx.old, ctx.new, explanation)
        prior = [recordings.available(b, log.unavailable_targets) for b in prior]
        if not include_side_effects:
            extracted, routed = repair_scope.resolve(ctx, explanation, extracted, prior, log)
            if not extracted and not routed:
                _no_fixes(log)
    if log.status:
        logger.warning("%s（%s）", log.status, log.reason)
        if plan_only:
            return _report(ctx, [], fields, [], [], [], log, [], include_side_effects)
        return []
    functions = {t.id: repair_scope.function(t) for t in ctx.targets}
    reused = {item["claim_id"] for item in log.routed_claims if item["reused"]}
    fresh = [c for c in extracted if c.id not in reused]
    extracted = [*extracted, *routed]
    known = set()
    for batch in prior:
        if not include_side_effects:
            batch = recordings.for_fixes(batch, extracted, functions, log.fix_links)
        known.update(key for key, _, _ in recordings.index(batch))
    issues = log.issues
    collect_issues = plan_only or diagnostics is not None
    promises = {c.id: c for c in extracted}
    plans = []
    # Extra caller requests do not change cache keys for unrelated fixes.
    groups = [fresh] if include_side_effects else [batch for batch in (fresh, routed) if batch]
    for group in groups:
        try:
            plans.extend(
                generate.plan(
                    group,
                    ctx,
                    provider=provider,
                    cache_dir=cache_dir,
                    issues=issues if collect_issues else None,
                    include_side_effects=include_side_effects,
                )
            )
        except budget.Exhausted:
            issues.append({"stage": "planning", "error": "生成探测时单例预算耗尽"})
            break
        except model.CacheMiss:
            issues.append(
                {"stage": "cache", "request": "generation", "claims": [c.id for c in group]}
            )
    probes = []
    retained = []
    with TemporaryDirectory(prefix="probes-") as folder:
        scripts = []
        for index, plan in enumerate(plans):
            for probe in mutate.expand(plan, issues=issues):
                if (
                    known
                    and recordings.identity(
                        probe, functions[plan.target], promises.get(plan.claim_id)
                    )
                    in known
                ):
                    retained.append((index, probe))
                    issues.append({"stage": "included", "probe": asdict(probe)})
                    continue
                imports = {}
                try:
                    checked, script = adapters.prepare(probe, ctx, imports=imports)
                except signatures.Rejected as exc:
                    issues.append({"stage": "signature", "error": str(exc), "probe": asdict(probe)})
                    continue
                except ValueError as exc:
                    if not collect_issues:
                        raise
                    issues.append({"stage": "render", "error": str(exc), "probe": asdict(probe)})
                    continue
                if (probe.args, probe.kwargs, probe.plan.receiver) != (
                    checked.args,
                    checked.kwargs,
                    checked.plan.receiver,
                ):
                    issues.append(
                        {
                            "stage": "repair",
                            "probe": asdict(probe),
                            "args": checked.args,
                            "kwargs": checked.kwargs,
                            "receiver": checked.plan.receiver,
                        }
                    )
                    if (
                        known
                        and recordings.identity(
                            checked, functions[plan.target], promises.get(plan.claim_id)
                        )
                        in known
                    ):
                        retained.append((index, checked))
                        issues.append({"stage": "included", "probe": asdict(checked)})
                        continue
                probe = checked
                path = Path(folder) / f"p{len(scripts) + 1:03d}.py"
                claim = promises.get(checked.plan.claim_id)
                schedule.add(
                    path.name,
                    checked,
                    bool(claim and claim.kind == "fix"),
                    imports,
                    (ctx.old, ctx.new),
                    runner.TIMEOUT,
                )
                path.write_bytes(script.encode())
                scripts.append(path)
                probes.append((index, probe))
        if collect_issues:
            staged = {
                p.plan.claim_id
                for _, p in (*probes, *retained)
                if p.plan.adapter == "scenario"
                or p.plan.adapter == "http"
                and len(p.args) > 1
                or p.plan.adapter == "sequence"
                and sum(s.get("repeat", 1) for s in p.args) > 1
            }
            for claim in extracted:
                if claim.id not in staged and claim.id not in reused:
                    issues.append(
                        {
                            "stage": "scenario",
                            "claim": claim.id,
                            "error": "No runnable multi-step plan",
                        }
                    )
        pairs = (
            runner.run_pair(
                repo,
                ctx.old,
                ctx.new,
                scripts,
                python=python,
                worktrees_dir=worktrees_dir,
                schedule=schedule,
            )
            if scripts
            else []
        )

    completed = []
    for path, item in zip(scripts, probes, strict=True):
        index, probe = item
        if path.name in schedule.skipped:
            issues.append(
                {
                    "stage": "budget",
                    "name": path.name,
                    "plan_index": index,
                    "claim_id": probe.plan.claim_id,
                    "mutation": asdict(probe.mutation) if probe.mutation else None,
                }
            )
        else:
            completed.append((path.name, item))
    if [p.name for p in pairs] != [name for name, _ in completed]:
        raise ValueError("Probe and result order disagree")
    probes = [item for _, item in completed]
    if plan_only:
        return _report(
            ctx, extracted, fields, plans, probes, pairs, log, included, include_side_effects
        )

    return review(
        [p for _, p in probes],
        pairs,
        functions,
        extracted,
        fields,
        previous=prior,
        include_side_effects=include_side_effects,
        normalize=normalize,
        compare=compare,
        diagnostics=log,
    )


def review(
    probes: list[Probe],
    pairs: list[Pair],
    functions: dict[str, str],
    extracted: list[Claim],
    fields: tuple[str, ...],
    *,
    previous: list[recordings.Batch] | None = None,
    include_side_effects: bool = False,
    normalize: Callable = normalization.normalize,
    compare: Callable = comparison.compare,
    diagnostics: Diagnostics | None = None,
) -> list[Card]:
    """Apply the same comparison and selection to fresh and previously recorded runs."""
    log = diagnostics if diagnostics is not None else Diagnostics()
    previous = [recordings.available(b, log.unavailable_targets) for b in previous or ()]
    if not include_side_effects:
        ids = {c.id for c in extracted}
        if any(p.plan.claim_id and p.plan.claim_id not in ids for p in probes):
            raise ValueError("Unknown claim for probe")
        extracted = [c for c in extracted if c.kind == "fix"]
        if not extracted:
            log.status, log.reason = "超出范围", "说明中没有修复承诺"
            return []
        current = recordings.for_fixes(
            recordings.Batch(probes, pairs, functions, extracted, fields), extracted, functions
        )
        probes, pairs = current.probes, current.pairs
        previous = [recordings.for_fixes(b, extracted, functions, log.fix_links) for b in previous]
    if previous:
        combined = recordings.combine(
            previous, recordings.Batch(probes, pairs, functions, extracted, fields), log.probe_sets
        )
        probes, pairs, functions = combined.probes, combined.pairs, combined.functions
        extracted, fields = combined.claims, combined.fields
        log.probe_sets["current"]["overlap"] += sum(i["stage"] == "included" for i in log.issues)
    promises = {c.id: c for c in extracted}
    reviews = []
    type_controls = (
        evidence.type_controls(probes, pairs) if normalize is normalization.normalize else {}
    )
    for probe, pair in zip(probes, pairs, strict=True):
        function = functions[probe.plan.target]
        entry = {"probe": pair.name, "function": function}
        for side, runs in (("old", pair.old), ("new", pair.new)):
            for trial, run in enumerate(runs, 1):
                if commands := run.get("version_queries"):
                    log.version_queries.append(
                        {"probe": pair.name, "side": side, "trial": trial, "commands": commands}
                    )
        claim = promises.get(probe.plan.claim_id)
        if probe.plan.claim_id and claim is None:
            raise ValueError("Unknown claim for probe")
        missing = normalization.timeout_side(pair)
        check = probe.plan.check
        partial = missing and claim and claim.kind == "fix" and check and check.op != "unchanged"
        if (pair.observed == "timeout" and not partial) or (
            normalize is not normalization.normalize
            and (not pair.stable or pair.observed == "unstable")
        ):
            if not pair.stable or pair.observed == "unstable":
                log.unstable.append({**entry, "reason": "不稳定", "old": pair.old, "new": pair.new})
            else:
                log.unavailable.append({**entry, "reason": "超时"})
            continue
        reasons = []
        if normalize is normalization.normalize:
            if len(pair.old) != 2 or len(pair.new) != 2:
                raise ValueError("Expected two runs per revision")
            # A sequence may also represent independent calls with meaningful boundaries.
            channel = function.rpartition(":")[2].casefold()
            stream = any(word in channel for word in ("stream", "chunk", "feed"))
            normalized = normalize(
                pair,
                claim,
                announced_fields=fields,
                function=function,
                stream=stream,
                reasons=reasons,
                type_control=type_controls.get(pair.name, ""),
            )
            if (
                normalized is not None
                and not missing
                and evidence.argument_mismatch(probe, normalized)
            ):
                normalized = None
                reasons = ["无法评估：调用类型不匹配"]
        else:
            normalized = normalize(pair, claim, announced_fields=fields)
        if normalized is None:
            reason = reasons[0] if reasons else "无可比结果"
            if missing and reason.startswith("无法评估："):
                # One setup failure and one timeout do not establish a shared
                # environment error on both revisions.
                log.unavailable.append({**entry, "reason": reason + "，另一版超时"})
            elif reason.startswith("无法评估："):
                log.unevaluable.append(
                    {**entry, "reason": reason, "old": pair.old, "new": pair.new}
                )
            elif reason == "不稳定":
                log.unstable.append({**entry, "reason": reason, "old": pair.old, "new": pair.new})
            else:
                log.unavailable.append({**entry, "reason": reason})
            if reason == "旧版没有该函数":
                log.normalization.append({**entry, "reasons": reasons})
            continue
        if reasons:
            log.normalization.append({**entry, "reasons": reasons})
        if partial:
            checked_side = "new" if missing == "old" else "old"
            run = getattr(normalized, checked_side)[0]
            log.partial_checks.append(
                {
                    **entry,
                    "timeout": missing,
                    "checked": checked_side,
                    "check": asdict(check),
                    "passed": comparison.passes(check, run, normalized.old[0], probe.plan.adapter),
                    "output": getattr(pair, checked_side)[0],
                }
            )
            if missing == "new":
                log.unavailable.append({**entry, "reason": "新版超时，仅检查旧版"})
                continue
        finding = compare(claim, probe, normalized)
        reviews.append(evidence.Review(probe, claim, normalized, finding))
    ranked = list(evidence.assess(reviews, include_side_effects=include_side_effects))
    selected = cards.select(
        [f for f in ranked if f.priority >= evidence.MIN_PRIORITY], functions=functions
    )
    chosen = {c.finding.evidence.name for c in selected}
    related = {
        other.evidence.name: c.finding.evidence.name for c in selected for other in c.same_origin
    }
    for f in ranked:
        name = f.evidence.name
        log.candidates.append(
            {
                "probe": name,
                "function": functions[f.probe.plan.target],
                "kind": f.kind,
                "cause": f.cause,
                "support": f.support,
                "priority": f.priority,
                **({"same_origin_as": related[name]} if name in related else {}),
                "status": "同源"
                if name in related
                else "出卡"
                if name in chosen
                else "合并或排序未入选"
                if f.priority >= evidence.MIN_PRIORITY
                else "低于出卡门槛"
                if f.priority
                else "证据不足",
            }
        )
    log.finish(selected, len(reviews))
    return selected
