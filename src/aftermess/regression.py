"""Score selected review cards against local annotations. Never pass labels to the planner."""

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from . import cards, judge, pipeline, recordings
from .schema import Card, Label, Score


@dataclass(frozen=True)
class CaseResult:
    id: str
    cards: list[Card]
    score: Score | None = None
    plan: pipeline.PlanReport | None = None
    diagnostics: pipeline.Diagnostics = field(default_factory=pipeline.Diagnostics)

    @property
    def excluded(self) -> bool:
        return self.diagnostics.status in pipeline.EXCLUDED

    def as_dict(self) -> dict:
        if self.plan is not None:
            return {"id": self.id, **self.plan.as_dict()}
        row = {
            "id": self.id,
            **self.diagnostics.outcome(self.cards),
            "cards": [cards.as_dict(c) for c in self.cards],
        }
        if self.score is not None and not self.excluded:
            row["score"] = asdict(self.score)
        if self.diagnostics.as_dict():
            row["diagnostics"] = self.diagnostics.as_dict()
        return row


@dataclass(frozen=True)
class Report:
    cases: list[CaseResult]

    def as_dict(self) -> dict:
        result = {"cases": [case.as_dict() for case in self.cases]}
        excluded = [
            {"id": c.id, **c.diagnostics.outcome(c.cards)} for c in self.cases if c.excluded
        ]
        if excluded:
            result["excluded_cases"] = excluded
        scores = [c.score for c in self.cases if c.score is not None and not c.excluded]
        if scores or (excluded and not any(c.plan for c in self.cases)):
            matched = sum(s.matched for s in scores)
            missed = sum(s.missed for s in scores)
            extra = sum(s.unlabelled for s in scores)
            weak = sum(len(s.weak_hits) for s in scores)
            issued = matched + weak + extra
            unavailable = Counter(
                item["reason"] for c in self.cases for item in c.diagnostics.unavailable
            )
            result["totals"] = {
                "scored_cases": len(scores),
                "positive_cases": sum(s.matched + s.missed > 0 for s in scores),
                "hit_cases": sum(s.matched > 0 for s in scores),
                "matched": matched,
                "missed": missed,
                "unlabelled": extra,
                "weak_hits": weak,
                "max_false_per_case": max((s.unlabelled for s in scores), default=None),
                "recall": matched / (matched + missed) if matched + missed else None,
                "precision": matched / issued if issued else None,
                "budget_skipped_count": sum(
                    row.get("diagnostics", {}).get("budget_skipped_count", 0)
                    for row in result["cases"]
                ),
                "unstable": sum(len(c.diagnostics.unstable) for c in self.cases),
                "unevaluable": sum(len(c.diagnostics.unevaluable) for c in self.cases),
                "unavailable": dict(unavailable),
            }
        return result

    def markdown(self) -> str:
        """Render completed reviews, keeping exclusions visible beside scored cases."""
        if any(c.plan for c in self.cases):
            raise ValueError("A plan must be reviewed before writing a report")
        data = self.as_dict()
        lines = [
            "# 检查报告",
            "",
            "| 案例 | 状态 | 原因 | 卡片 | 可比较探测 | 预算省略（含变体） | 强卡命中 / 应检 | 未匹配 |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for case, row in zip(self.cases, data["cases"], strict=True):
            score = row.get("score")
            hits = f"{score['matched']} / {score['matched'] + score['missed']}" if score else "—"
            detail = row.get("diagnostics", {})
            skipped = detail.get("budget_skipped_count", 0)
            variants = detail.get("budget_skipped_variants", 0)
            cells = (
                case.id,
                row["status"],
                row.get("reason", "—"),
                len(case.cards),
                case.diagnostics.comparable_count,
                f"{skipped}（变体 {variants}）",
                hits,
                score["unlabelled"] if score else "—",
            )
            text = [" ".join(str(v).splitlines()).replace("|", r"\|") for v in cells]
            lines.append("| " + " | ".join(text) + " |")
        lines.extend(
            [
                "",
                "未覆盖的案例计入召回分母，未命中的强卡计为漏检。无法评估和超出范围的案例不计入召回分母。",
            ]
        )
        if totals := data.get("totals"):
            denominator = totals["matched"] + totals["missed"]
            recall = f"{totals['matched']} / {denominator}" if denominator else "—"
            issued = totals["matched"] + totals["weak_hits"] + totals["unlabelled"]
            precision = f"{totals['matched']} / {issued}" if issued else "—"
            lines.append(
                f"参与评分 {totals['scored_cases']} 例，强卡召回 {recall}，严格精度 {precision}。"
            )
        for case in self.cases:
            for card in case.cards:
                if card.same_origin:
                    probes = "、".join(f.evidence.name for f in card.same_origin)
                    lines.append(f"\n- {case.id} · {card.finding.evidence.name} · 同源 {probes}")
            for target in case.diagnostics.unavailable_targets:
                lines.append(
                    f"\n- {case.id} · {target['function']} · 无法评估（{target['reason']}）"
                )
            for item in case.diagnostics.excluded_claims:
                quote = " ".join(item["claim"]["quote"].splitlines())
                lines.append(
                    f"\n- {case.id} · {item['function']} · {item['status']}（{item['reason']}）“{quote}”"
                )
            for route in case.diagnostics.routed_claims:
                lines.append(
                    f"\n- {case.id} · {route['claim_id']} · {route['source']} 通过 {route['function']} 检查"
                )
        return "\n".join(lines) + "\n"


def _score(case: Path, selected: list[Card], *, include_side_effects: bool = False) -> Score | None:
    path = case / "verdict.yaml"
    if not path.is_file():
        return None
    verdict = yaml.safe_load(path.read_bytes()) or {}
    if verdict.get("card_valid") is None:
        return None
    rows = verdict.get("mismatches") or []
    if not include_side_effects:
        rows = [row for row in rows if row["kind"] == "not_fixed"]
    records = {}
    actual = case / "actual.json"
    if selected and rows and actual.is_file():
        records = json.loads(actual.read_bytes())["probes"]
    more = case / "supplemental" / "original.json"
    if selected and more.is_file():
        records.update(json.loads(more.read_bytes()))
    gold = []
    for row in rows:
        name = row["probe"].removesuffix(".py")
        if not name.isidentifier():
            raise ValueError("Invalid reference probe name")
        note = row.get("note") or ""
        strength = row.get("strength") or ("weak" if "【弱卡】" in note else "strong")
        if strength not in ("strong", "weak"):
            raise ValueError("Invalid label strength")
        file = name + ".py"
        source = next(
            (
                (case / folder / file).read_text(encoding="utf-8-sig")
                for folder in ("probes", "supplemental")
                if (case / folder / file).is_file()
            ),
            "",
        )
        rec = records.get(file, {})
        gold.append(
            Label(
                name,
                row["kind"],
                strength,
                note,
                source,
                rec["old"][0] if rec else None,
                rec["new"][0] if rec else None,
            )
        )
    return judge.score(selected, gold)


def _recorded(
    data: dict,
    meta: dict,
    text: str,
    log: pipeline.Diagnostics,
    *,
    include_plans: tuple[Path, ...] = (),
    include_side_effects: bool = False,
) -> list[Card]:
    """Review data without requesting new inputs, running scripts or reading labels."""
    old, new = meta["parent"], meta["commit"]
    saved = recordings.select(include_plans, old, new, data.get("id"))
    prior, keys = recordings.previous([*saved, *data.get("included", [])], old, new, text)
    batch = recordings.read(data, old, new, text, prior=keys)
    log.issues.extend(data.get("issues", []))
    log.imports.extend(data.get("imports", []))
    log.excluded_claims.extend(data.get("excluded_claims", []))
    log.unavailable_targets.extend(data.get("unavailable_targets", []))
    log.routed_claims.extend(data.get("routed_claims", []))
    log.fix_links.extend(data.get("fix_links", []))
    if data.get("status") in (*pipeline.EXCLUDED, "未覆盖"):
        if batch.pairs or data["plans"] or not data.get("reason"):
            raise ValueError("Inconsistent early review result")
        log.status, log.reason = data["status"], data["reason"]
        return []
    if include_side_effects and data.get("scope") == "fixes":
        raise ValueError("A fix-only plan lacks ordinary inputs. Generate a new full review.")
    if (
        not include_side_effects
        and data.get("scope") != "fixes"
        and any(c.kind == "fix" for c in batch.claims)
    ):
        raise ValueError(
            "Legacy plans can label new features as fixes. Use --include-side-effects "
            "for the original scope or --include-plan with a new fix review."
        )
    return pipeline.review(
        batch.probes,
        batch.pairs,
        batch.functions,
        batch.claims,
        batch.fields,
        previous=prior,
        include_side_effects=include_side_effects,
        diagnostics=log,
    )


def run_case(case: Path, *, recorded: dict | None = None, **options) -> CaseResult:
    """Finish the review before reading reference inputs, results or verdicts."""
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = Path(meta["repo"])
    if not repo.is_absolute():
        repo = case / repo
    text = (case / "explanation.md").read_bytes().decode("utf-8-sig")
    log = pipeline.Diagnostics()
    include_side_effects = options.get("include_side_effects", False)
    if recorded is not None:
        if recorded["id"] != case.name:
            raise ValueError("Cached case ID mismatch")
        selected = _recorded(
            recorded,
            meta,
            text,
            log,
            include_plans=options.get("include_plans", ()),
            include_side_effects=include_side_effects,
        )
    else:
        if options.get("include_plans"):
            options["case_id"] = case.name
        selected = pipeline.audit(
            repo, meta["parent"], meta["commit"], text, diagnostics=log, **options
        )
    if isinstance(selected, pipeline.PlanReport):
        return CaseResult(case.name, [], plan=selected, diagnostics=log)
    score = (
        None
        if log.status in pipeline.EXCLUDED
        else _score(case, selected, include_side_effects=include_side_effects)
    )
    return CaseResult(case.name, selected, score, diagnostics=log)


def evaluate(
    cases: Path, *, case_ids: list[str] | None = None, from_plan: Path | None = None, **options
) -> Report:
    """Run c01 through c16 in order, or an explicitly selected subset."""
    ids = case_ids or [f"c{i:02d}" for i in range(1, 17)]
    available = [d for d in cases.iterdir() if d.is_dir()]
    selected = []
    for key in ids:
        matches = [p for p in available if key in (p.name, p.name.split("_", 1)[0])]
        if len(matches) != 1:
            raise ValueError(f"Expected one case for {key}, found {len(matches)}")
        selected.append(matches[0])
    saved = {}
    if from_plan is not None:
        if options.get("plan_only") or options.get("python"):
            raise ValueError("A recorded run cannot be combined with --python or --plan-only")
        data = json.loads(from_plan.read_bytes())["cases"]
        saved = {r["id"]: r for r in data}
        if len(saved) != len(data) or any(p.name not in saved for p in selected):
            raise ValueError("Missing or duplicate cases in plan report")
    return Report([run_case(p, recorded=saved.get(p.name), **options) for p in selected])
