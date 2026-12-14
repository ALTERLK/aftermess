"""Time limits for an audit. Each process imports its own checkout from scratch."""

from dataclasses import dataclass, field
from time import monotonic

from .schema import Probe

CASE_SECONDS = 15 * 60
CLEANUP_SECONDS = 10
MAX_TRIAL_SECONDS = 75


class Exhausted(Exception):
    """A case ran out of time, distinct from a timed-out observation."""


def remaining(deadline: float) -> float:
    return max(0.0, deadline - monotonic())


@dataclass(frozen=True)
class Window:
    old: float
    new: float
    priority: tuple[bool, bool, bool]

    def required(self, upgrade: bool) -> float:
        # Two trials per side, plus a fresh old writer for each upgrade trial.
        return 2 * (self.old + self.new + (self.old if upgrade else 0))


@dataclass
class Schedule:
    """Admit whole comparisons, retaining original identifiers across omissions."""

    deadline: float = field(default_factory=lambda: monotonic() + CASE_SECONDS - CLEANUP_SECONDS)
    imports: dict[tuple[str, str], float] = field(default_factory=dict)
    windows: dict[str, Window] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)

    def add(
        self,
        name: str,
        probe: Probe,
        fix: bool,
        files: dict[str, set[str]],
        revisions: tuple[str, str],
        base: float,
    ) -> None:
        def limit(sha: str) -> float:
            seconds = sum(self.imports.get((sha, path), 0) for path in files[sha])
            return min(MAX_TRIAL_SECONDS, base + 1.2 * seconds)

        seed = probe.mutation is None
        # Start with the original input of each repair plan, before its variants.
        priority = (not fix, not seed, not probe.plan.mutations)
        self.windows[name] = Window(limit(revisions[0]), limit(revisions[1]), priority)

    def admit(self, name: str, upgrade: bool) -> bool:
        if remaining(self.deadline) >= self.windows[name].required(upgrade):
            return True
        self.skipped.add(name)
        return False
