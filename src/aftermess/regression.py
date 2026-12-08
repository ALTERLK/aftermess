"""Score selected review cards against local annotations. Never pass labels to the planner."""

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from . import cards, judge, mutate, pipeline, runner
from .schema import Card, Check, Label, Mutation, Pair, Plan, Score, parse_claims


@dataclass(frozen=True)
class CaseResult:
    id: str
    cards: list[Card]
    score: Score | None = None
    plan: pipeline.PlanReport | None = None
    diagnostics: pipeline.Diagnostics = field(default_factory=pipeline.Diagnostics)

    def as_dict(self) -> dict:
        if self.plan is not None:
            return {"id": self.id, **self.plan.as_dict()}
        row = {"id": self.id, "cards": [cards.as_dict(c) for c in self.cards]}
        if self.score is not None:
            row["score"] = asdict(self.score)
        if self.diagnostics.as_dict():
            row["diagnostics"] = self.diagnostics.as_dict()
        return row


@dataclass(frozen=True)
class Report:
    cases: list[CaseResult]

    def as_dict(self) -> dict:
        result = {"cases": [case.as_dict() for case in self.cases]}
        scores = [c.score for c in self.cases if c.score is not None]
        if scores:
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
                "max_false_per_case": max(s.unlabelled for s in scores),
                "recall": matched / (matched + missed) if matched + missed else None,
                "precision": matched / issued if issued else None,
                "unstable": sum(len(c.diagnostics.unstable) for c in self.cases),
                "unevaluable": sum(len(c.diagnostics.unevaluable) for c in self.cases),
                "unavailable": dict(unavailable),
            }
        return result


def _score(case: Path, selected: list[Card]) -> Score | None:
    path = case / "verdict.yaml"
    if not path.is_file():
        return None
    verdict = yaml.safe_load(path.read_bytes()) or {}
    if verdict.get("card_valid") is None:
        return None
    rows = verdict.get("mismatches") or []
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


def _recorded(data: dict, meta: dict, text: str, log: pipeline.Diagnostics) -> list[Card]:
    """Reuse plan-only outputs as data. No source, provider, code execution or labels needed."""
    if (data["old"], data["new"]) != (meta["parent"], meta["commit"]):
        raise ValueError("Cached revisions do not match the case")
    promises = parse_claims({"claims": data["claims"]}, explanation=text)
    functions = {}
    probes, pairs = [], []
    log.issues.extend(data.get("issues", []))

    def key(probe):
        # Older records predate optional entry identifiers.
        if isinstance(probe, dict):
            probe = {
                **probe,
                "plan": {
                    k: v
                    for k, v in probe["plan"].items()
                    if k not in {"entry", "env", "watch", "stubs"} or v
                },
            }
        return json.dumps(probe, sort_keys=True, ensure_ascii=False, allow_nan=False)

    rejected = Counter(key(i["probe"]) for i in log.issues if i["stage"] == "render")
    for row in data["plans"]:
        details = {k: v for k, v in row.items() if k not in ("file", "function", "probes")}
        details["mutations"] = tuple(Mutation(**m) for m in details.get("mutations", []))
        if details.get("check"):
            details["check"] = Check(**details["check"])
        seed = Plan(**details)
        name = f"{row['file']}:{row['function']}"
        if functions.setdefault(seed.target, name) != name:
            raise ValueError("Inconsistent cached target")
        expected = {p.mutation: p for p in mutate.expand(seed)}
        for item in row["probes"]:
            mutation = Mutation(**item["mutation"]) if item["mutation"] else None
            probe = expected.pop(mutation, None)
            if not probe or key([probe.args, probe.kwargs]) != key([item["args"], item["kwargs"]]):
                raise ValueError("Cached input does not match its plan")
            pair = Pair(**item["result"])
            if pair.name != f"p{len(pairs) + 1:03d}.py" or len(pair.old) != 2 or len(pair.new) != 2:
                raise ValueError("Invalid cached probe order or repetition count")
            summary = runner.summarize(pair.old, pair.new)
            if any(getattr(pair, k) != v for k, v in summary.items()):
                raise ValueError("Inconsistent cached observations")
            probes.append(probe)
            pairs.append(pair)
        for omitted in expected.values():
            rejected[key(asdict(omitted))] -= 1
    if any(rejected.values()):
        raise ValueError("Incomplete cached probe set")
    return pipeline.review(
        probes, pairs, functions, promises, tuple(data["announced_fields"]), diagnostics=log
    )


def run_case(case: Path, *, recorded: dict | None = None, **options) -> CaseResult:
    """Finish the review before reading reference inputs, results or verdicts."""
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = Path(meta["repo"])
    if not repo.is_absolute():
        repo = case / repo
    text = (case / "explanation.md").read_bytes().decode("utf-8-sig")
    log = pipeline.Diagnostics()
    if recorded is not None:
        if recorded["id"] != case.name:
            raise ValueError("Cached case ID mismatch")
        selected = _recorded(recorded, meta, text, log)
    else:
        selected = pipeline.audit(
            repo, meta["parent"], meta["commit"], text, diagnostics=log, **options
        )
    if isinstance(selected, pipeline.PlanReport):
        return CaseResult(case.name, [], plan=selected)
    return CaseResult(case.name, selected, _score(case, selected), diagnostics=log)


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
