"""Run generated reviews over the local case suite, keeping labels out of requests."""

from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from . import cards, judge, pipeline
from .schema import Card, Label, Score


@dataclass(frozen=True)
class CaseResult:
    id: str
    cards: list[Card]
    score: Score | None = None
    plan: pipeline.PlanReport | None = None

    def as_dict(self) -> dict:
        if self.plan is not None:
            return {"id": self.id, **self.plan.as_dict()}
        row = {"id": self.id, "cards": [cards.as_dict(c) for c in self.cards]}
        if self.score is not None:
            row["score"] = asdict(self.score)
        return row


@dataclass(frozen=True)
class Report:
    cases: list[CaseResult]

    def as_dict(self) -> dict:
        return {"cases": [case.as_dict() for case in self.cases]}


def _score(case: Path, selected: list[Card]) -> Score | None:
    path = case / "verdict.yaml"
    if not path.is_file():
        return None
    verdict = yaml.safe_load(path.read_bytes()) or {}
    if verdict.get("card_valid") is None:
        return None
    gold = [Label(row["probe"], row["kind"]) for row in verdict["mismatches"]]
    try:
        return judge.score(selected, gold)
    except NotImplementedError:
        return None


def run_case(case: Path, **options) -> CaseResult:
    """Review one case using only the revision metadata and original explanation."""
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = Path(meta["repo"])
    if not repo.is_absolute():
        repo = case / repo
    text = (case / "explanation.md").read_bytes().decode("utf-8-sig")
    selected = pipeline.audit(repo, meta["parent"], meta["commit"], text, **options)
    if isinstance(selected, pipeline.PlanReport):
        return CaseResult(case.name, [], plan=selected)
    return CaseResult(case.name, selected, _score(case, selected))


def evaluate(cases: Path, *, case_ids: list[str] | None = None, **options) -> Report:
    """Run c01 through c16 in order, or an explicitly selected subset."""
    ids = case_ids or [f"c{i:02d}" for i in range(1, 17)]
    available = [d for d in cases.iterdir() if d.is_dir()]
    selected = []
    for key in ids:
        matches = [p for p in available if key in (p.name, p.name.split("_", 1)[0])]
        if len(matches) != 1:
            raise ValueError(f"Expected one case for {key}, found {len(matches)}")
        selected.append(matches[0])
    return Report([run_case(p, **options) for p in selected])
