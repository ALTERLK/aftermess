"""Data exchanged by the static scanner, planner and two-revision runner."""

import logging
import math
import re
from collections.abc import Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal, NotRequired, TypedDict


@dataclass(frozen=True)
class Module:
    """Import identity in one checkout, including namespace packages."""

    name: str
    packaged: bool

    @classmethod
    def from_file(cls, file: str, packages: Collection[str]) -> "Module":
        path = PurePosixPath(file)
        parts = path.with_suffix("").parts
        if len(parts) > 1 and parts[0] == "src" and "src" not in packages:
            parts = parts[1:]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        return cls(".".join(parts), any(p.as_posix() in packages for p in path.parents))


@dataclass(frozen=True)
class Definition:
    file: str
    line: int
    signature: str
    source: str


@dataclass(frozen=True)
class CallSite:
    revision: str
    file: str
    line: int
    expression: str


@dataclass(frozen=True)
class Target:
    id: str
    function: str
    old: Definition | None
    new: Definition | None
    call_sites: tuple[CallSite, ...] = ()
    tests: tuple[CallSite, ...] = ()
    constants: tuple[str, ...] = ()
    record: bool = False


@dataclass(frozen=True)
class Boundary:
    """A comparison bound on a parameter or on the size of its value."""

    target: str
    parameter: str
    limit: int | float
    direction: int
    length: bool = False
    source: str = ""


@dataclass(frozen=True)
class Entry:
    """A shared caller, application factory or script found in both snapshots."""

    adapter: str
    file: str
    function: str
    targets: tuple[str, ...]
    old: Definition | None = None
    new: Definition | None = None
    routes: tuple[tuple[str, str], ...] = ()
    options: tuple[str, ...] = ()
    related_routes: tuple[tuple[str, str, str], ...] = ()

    @property
    def id(self) -> str:
        return f"{self.adapter}:{self.file}" + (f":{self.function}" if self.function else "")


@dataclass(frozen=True)
class Resource:
    id: str
    file: str
    name: str
    constructor: str
    methods: dict[str, str]
    external_mappings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Service:
    id: str
    kind: str


@dataclass(frozen=True)
class Context:
    old: str
    new: str
    diff: str
    targets: tuple[Target, ...]
    skipped: tuple[str, ...] = ()
    # Keep the per-definition inputs of the first planning pass stable across
    # local pairing and discovery of declarative, constructor-only constraints.
    changes: tuple[Target, ...] | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    boundaries: tuple[Boundary, ...] = ()
    replays: tuple["Plan", ...] = ()
    entries: tuple[Entry, ...] = ()
    resources: tuple[Resource, ...] = ()
    services: tuple[Service, ...] = ()
    variables: tuple[str, ...] = ()
    actions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    members: dict[tuple[str, str], tuple[Definition | None, Definition | None]] = field(
        default_factory=dict, repr=False
    )
    modules: dict[str, dict[str, Module]] = field(default_factory=dict, repr=False)

    def module(self, revision: str, file: str) -> Module:
        if revision in self.modules:
            return self.modules[revision][file]
        return Module.from_file(file, ())

    @property
    def planning_targets(self) -> tuple[Target, ...]:
        return self.targets if self.changes is None else self.changes


@dataclass(frozen=True)
class Claim:
    id: str
    quote: str
    kind: Literal["fix", "unchanged"]
    target: str
    scope: str
    property: str


@dataclass(frozen=True)
class Mutation:
    path: str
    op: str

    def parts(self) -> tuple[str | int, ...]:
        """Paths select JSON items, e.g. args[0].text or kwargs.options[2]."""
        if not re.fullmatch(r"(?:args\[[0-9]+\]|kwargs\.\w+)(?:\[[0-9]+\]|\.\w[\w-]*)*", self.path):
            raise ValueError(f"Invalid mutation path: {self.path}")
        return tuple(
            int(index) if index else name
            for name, index in re.findall(r"(\w[\w-]*)|\[([0-9]+)\]", self.path)
        )


@dataclass(frozen=True)
class Check:
    op: str
    value: object = None


@dataclass(frozen=True)
class Plan:
    """One seed. Ordinary usage has a target and no associated claim."""

    target: str | None = None
    claim_id: str | None = None
    adapter: str = "direct"
    args: list = field(default_factory=list)
    kwargs: dict = field(default_factory=dict)
    mutations: tuple[Mutation, ...] = ()
    observe: str = "return"
    check: Check | None = None
    receiver: dict | None = None
    origin: str = ""
    decision: str = ""
    entry: str | None = None
    stubs: dict = field(default_factory=dict)
    env: dict = field(default_factory=dict)
    watch: dict | None = None


@dataclass(frozen=True)
class Probe:
    """One concrete input, retaining the source plan and the applied mutation."""

    plan: Plan
    args: list
    kwargs: dict
    mutation: Mutation | None = None
    type_mismatch: bool = False


class Observation(TypedDict):
    stdout: str
    exception: str | None
    message: str | None
    exit_code: int
    timeout: bool
    version_queries: NotRequired[list[list[str]]]
    captured_stdout: NotRequired[str]
    stderr: NotRequired[str]


@dataclass(frozen=True)
class Pair:
    name: str
    old: list[Observation]
    new: list[Observation]
    stable: bool
    observed: str
    message_differs: bool
    python_executable: str
    python_version: str


@dataclass(frozen=True)
class Finding:
    kind: Literal["not_fixed", "side_effect"]
    probe: Probe
    evidence: Pair
    claim: Claim | None
    cause: str = ""
    support: str = ""
    priority: int = 0
    group: tuple[str, ...] = ()
    needs_control: bool = False
    presentation: bool = False


@dataclass(frozen=True)
class Card:
    finding: Finding
    description: str
    function: str = ""
    same_origin: tuple[Finding, ...] = ()


@dataclass(frozen=True)
class Label:
    probe: str
    kind: Literal["not_fixed", "side_effect", "wrong_reason"]
    strength: Literal["strong", "weak"] = "strong"
    note: str = ""
    source: str = ""
    old: Observation | None = None
    new: Observation | None = None


@dataclass(frozen=True)
class Score:
    matched: int
    missed: int
    unlabelled: int
    hits: tuple[dict, ...] = ()
    misses: tuple[str, ...] = ()
    false_positives: tuple[str, ...] = ()
    weak_hits: tuple[dict, ...] = ()


def _object(value: object, allowed: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError(f"Expected an object with fields from {sorted(allowed)}")
    return value


def _list(value: object, name: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _choice(value: object, name: str, allowed: set[str]) -> str:
    text = _text(value, name)
    if text not in allowed:
        raise ValueError(f"Unknown {name}: {text}")
    return text


def parse_announced_fields(data: dict) -> tuple[str, ...]:
    """Read the declaration independently, including when there are no claims."""
    _object(data, {"claims", "announced_fields"})
    values = _list(data.get("announced_fields", []), "announced_fields")
    return tuple(_text(v, "announced field") for v in values)


def parse_claims(
    data: dict, *, explanation: str | None = None, targets: Collection[str] | None = None
) -> list[Claim]:
    """Validate the envelope and, when supplied, bind quotes and target IDs to the input."""
    parse_announced_fields(data)
    seen = set()
    claims = []
    for row in _list(data.get("claims"), "claims"):
        names = {"id", "quote", "kind", "target", "scope", "property"}
        _object(row, names)
        fields = {name: _text(row.get(name), name) for name in names}
        _choice(fields["kind"], "kind", {"fix", "unchanged"})
        claim = Claim(**fields)
        if claim.id in seen:
            raise ValueError(f"Duplicate claim id: {claim.id}")
        if explanation is not None and claim.quote not in explanation:
            raise ValueError(f"Quote not found in explanation: {claim.id}")
        if targets is not None and claim.target not in targets:
            raise ValueError(f"Unknown target: {claim.target}")
        seen.add(claim.id)
        claims.append(claim)
    return claims


def _parse_check(raw: object) -> Check:
    row = _object(raw, {"op", "value"})
    op = _choice(
        row.get("op"), "check", {"equals", "contains", "not_contains", "no_error", "unchanged"}
    )
    if ("value" in row) != (op in {"equals", "contains", "not_contains"}):
        raise ValueError(f"Incompatible value field for check {op}")
    return Check(op, deepcopy(row.get("value")))


def _parse_mutation(raw: object, issues: list[dict] | None, target: str | None) -> Mutation:
    if not isinstance(raw, dict):
        raise ValueError("Expected a mutation object")
    row = {k: raw[k] for k in ("path", "op") if k in raw}
    extra = sorted(raw.keys() - row.keys())
    if extra:
        detail = "Ignored extra mutation fields"
        logging.getLogger(__name__).warning("%s: %s", detail, extra)
        if issues is not None:
            issues.append(
                dict(
                    stage="mutation",
                    target=target,
                    path=row.get("path"),
                    fields=extra,
                    error=detail,
                )
            )
    path = _text(row.get("path"), "mutation path")
    op = _choice(
        row.get("op"),
        "mutation",
        {"space", "quote", "quote_path", "spaced_path", "upper", "lower", "nest", "escape"},
    )
    mutation = Mutation(path, op)
    mutation.parts()
    return mutation


def _validate_json(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Object keys must be strings")
            _validate_json(item)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item)
    elif value is None or isinstance(value, (str, bool, int)):
        return
    elif not isinstance(value, float) or not math.isfinite(value):
        raise ValueError("Expected a JSON value")


def plan_rows(data: dict, issues: list[dict] | None) -> list:
    """Read proposals without applying any sibling fields as defaults or instructions."""
    if not isinstance(data, dict) or not isinstance(data.get("plans"), list):
        raise ValueError("Expected an object with a plans list")
    extra = data.keys() - {"plans"}
    if extra:
        if issues is None:
            raise ValueError("Expected an object with a plans list only")
        issues.append(
            {
                "stage": "envelope",
                "error": "Ignored fields outside the plans list",
                "fields": sorted(extra),
            }
        )
    return data["plans"]


def parse_plans(
    data: dict,
    *,
    claims: Sequence[Claim] | None = None,
    targets: Collection[str] | None = None,
    issues: list[dict] | None = None,
) -> list[Plan]:
    """Parse data-only plans. An ordinary input references its target directly."""
    _object(data, {"plans"})
    _validate_json(data)
    by_id = {c.id: c for c in claims or ()}
    plans = []
    for raw in _list(data.get("plans"), "plans"):
        row = _object(
            raw,
            {
                "target",
                "claim_id",
                "adapter",
                "args",
                "kwargs",
                "mutations",
                "observe",
                "check",
                "receiver",
                "entry",
                "env",
                "stubs",
                "watch",
            },
        )
        target = row.get("target")
        claim_id = row.get("claim_id")
        if claim_id is not None:
            _text(claim_id, "claim_id")
            if claims is not None:
                if claim_id not in by_id:
                    raise ValueError(f"Unknown claim id: {claim_id}")
                linked = by_id[claim_id].target
                if target is not None and target != linked:
                    raise ValueError(f"Target differs from claim: {claim_id}")
                target = linked
        if target is not None or claim_id is None or targets is not None:
            _text(target, "target")
            if targets is not None and target not in targets:
                raise ValueError(f"Unknown target: {target}")
        args = _list(row.get("args", []), "args")
        kwargs = row.get("kwargs", {})
        if not isinstance(kwargs, dict):
            raise ValueError("kwargs must be an object")
        # Old observation files can still be compared. A live plan always has
        # a target catalog, and rendering rejects archived substitutes too.
        adapters = {"direct", "sequence", "cli", "http", "public", "scenario"}
        if targets is None:
            adapters.add("mock")
        adapter = _choice(row.get("adapter", "direct"), "adapter", adapters)
        entry = row.get("entry")
        if entry is not None:
            _text(entry, "entry")
            if adapter not in {"cli", "http", "public", "scenario"}:
                raise ValueError("Unexpected public entry")
        observe = _choice(
            row.get("observe", "return"), "observe", {"return", "stdout", "exception", "calls"}
        )
        receiver = row.get("receiver")
        if not all(isinstance(row.get(k, {}), dict) for k in ("env", "stubs", "watch")):
            raise ValueError("Expected mappings for env, stubs and watch")
        if receiver is not None:
            fields = {"args", "kwargs"}
            if targets is None:
                fields.add("attrs")
            _object(receiver, fields)
        mutations = _list(row.get("mutations", []), "mutations")
        check = row.get("check")
        if claim_id is not None or check is not None:
            check = _parse_check(check)
        plans.append(
            Plan(
                target=target,
                claim_id=claim_id,
                adapter=adapter,
                args=deepcopy(args),
                kwargs=deepcopy(kwargs),
                mutations=tuple(_parse_mutation(m, issues, target) for m in mutations),
                observe=observe,
                check=check,
                receiver=deepcopy(receiver),
                entry=entry,
                env=deepcopy(row.get("env", {})),
                stubs=deepcopy(row.get("stubs", {})),
                watch=deepcopy(row.get("watch")),
            )
        )
    return plans
