"""Read previous observations as data and bind them to the same two revisions."""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import mutate, runner
from .schema import Check, Claim, Mutation, Pair, Plan, Probe, parse_announced_fields, parse_claims


@dataclass
class Batch:
    probes: list[Probe]
    pairs: list[Pair]
    functions: dict[str, str]
    claims: list[Claim]
    fields: tuple[str, ...]


def select(paths: tuple[Path, ...], old: str, new: str, case: str | None = None) -> list[dict]:
    """Accept an individual plan or an archive containing multiple independent cases."""
    selected = []
    for path in paths:
        data = json.loads(path.read_bytes())
        rows = data.get("cases", [data])
        if case is not None and "cases" in data:
            rows = [row for row in rows if row.get("id") == case]
            if not rows:
                continue  # A batch can add cases that have no previous run.
        elif "cases" in data:
            rows = [row for row in rows if (row["old"], row["new"]) == (old, new)]
        if len(rows) != 1:
            raise ValueError("Expected a single matching prior run")
        row = rows[0]
        if case is not None and row.get("id", case) != case:
            raise ValueError("Cached case ID mismatch")
        if (row["old"], row["new"]) != (old, new):
            raise ValueError("Cached revisions do not match")
        selected.extend(row.get("included", []))
        selected.append({k: v for k, v in row.items() if k != "included"})
    return selected


def _key(probe):
    if isinstance(probe, dict):
        # Earlier plans predate optional entry identifiers.
        probe = {
            **{k: v for k, v in probe.items() if k != "type_mismatch"},
            "plan": {
                k: v
                for k, v in probe["plan"].items()
                if k not in {"entry", "env", "watch", "stubs"} or v
            },
        }
    return json.dumps(probe, sort_keys=True, ensure_ascii=False, allow_nan=False)


def read(data: dict, old: str, new: str, text: str, *, prior: set[str] | None = None) -> Batch:
    """Verify the input, quote, run count and derived outcomes before any reuse."""
    if (data["old"], data["new"]) != (old, new):
        raise ValueError("Cached revisions do not match the case")
    promises = parse_claims({"claims": data["claims"]}, explanation=text)
    known = {c.id: c for c in promises}
    fields = parse_announced_fields({"announced_fields": list(data["announced_fields"])})
    functions = dict(data.get("claim_functions", {}))
    if not functions.keys() <= {c.target for c in promises} or not all(
        isinstance(name, str) and ":" in name for name in functions.values()
    ):
        raise ValueError("Invalid cached claim targets")
    probes, pairs = [], []
    repairs = defaultdict(list)
    for issue in data.get("issues", []):
        if issue["stage"] == "repair":
            repairs[_key(issue["probe"])].append(issue)
    rejected = Counter(
        _key(i["probe"]) for i in data.get("issues", []) if i["stage"] in {"render", "signature"}
    )
    reused = Counter(_key(i["probe"]) for i in data.get("issues", []) if i["stage"] == "included")
    skipped = {}
    for item in data.get("issues", []):
        if item["stage"] == "budget":
            mutation = Mutation(**item["mutation"]) if item["mutation"] else None
            slot = (item["plan_index"], mutation)
            if slot in skipped:
                raise ValueError("Duplicate budget omission")
            skipped[slot] = item
    index = 0
    for row_index, row in enumerate(data["plans"]):
        details = {k: v for k, v in row.items() if k not in ("file", "function", "probes")}
        details["mutations"] = tuple(Mutation(**m) for m in details.get("mutations", []))
        if details.get("check"):
            details["check"] = Check(**details["check"])
        seed = Plan(**details)
        if seed.claim_id is not None and seed.claim_id not in known:
            raise ValueError("Unknown claim for cached probe")
        name = f"{row['file']}:{row['function']}"
        if functions.setdefault(seed.target, name) != name:
            raise ValueError("Inconsistent cached target")
        expected = {p.mutation: p for p in mutate.expand(seed)}
        if repairs:
            for m, original in expected.items():
                if changes := repairs.get(_key(asdict(original))):
                    change = changes.pop()
                    expected[m] = replace(
                        original,
                        plan=replace(seed, receiver=change["receiver"]),
                        args=change["args"],
                        kwargs=change["kwargs"],
                    )
        # An omitted input keeps its original script number. Require the exact
        # plan and mutation, so a missing observation cannot shift later results.
        names = {}
        observed = [Mutation(**p["mutation"]) if p["mutation"] else None for p in row["probes"]]
        for mutation in list(expected):
            absent = skipped.pop((row_index, mutation), None)
            if not absent and mutation not in observed:
                continue
            index += 1
            filename = f"p{index:03d}.py"
            if absent:
                if absent["name"] != filename or absent["claim_id"] != seed.claim_id:
                    raise ValueError("Invalid budget omission")
                del expected[mutation]
            else:
                names[mutation] = filename
        if list(names) != observed:
            raise ValueError("Invalid cached probe order or input")
        for mutation, item in zip(observed, row["probes"], strict=True):
            probe = expected.pop(mutation, None)
            if not probe or _key([probe.args, probe.kwargs]) != _key(
                [item["args"], item["kwargs"]]
            ):
                raise ValueError("Cached input does not match its plan")
            pair = Pair(**item["result"])
            if pair.name != names[mutation] or len(pair.old) != 2 or len(pair.new) != 2:
                raise ValueError("Invalid cached probe order or repetition count")
            summary = runner.summarize(pair.old, pair.new)
            if any(getattr(pair, k) != v for k, v in summary.items()):
                raise ValueError("Inconsistent cached observations")
            if type(item.get("type_mismatch", False)) is not bool:
                raise ValueError("Invalid cached annotation flag")
            probes.append(replace(probe, type_mismatch=item.get("type_mismatch", False)))
            pairs.append(pair)
        for omitted in expected.values():
            key = _key(asdict(omitted))
            if reused[key] and prior and identity(omitted, name, known.get(seed.claim_id)) in prior:
                reused[key] -= 1
            else:
                rejected[key] -= 1
    if skipped or any(rejected.values()) or any(reused.values()) or any(repairs.values()):
        raise ValueError("Incomplete cached probe set")
    return Batch(probes, pairs, functions, promises, fields)


def identity(probe: Probe, function: str, claim: Claim | None):
    """Generated identifiers and seed provenance are local to one planning pass."""
    plan = probe.plan
    return _key(
        [
            function,
            plan.adapter,
            plan.entry,
            plan.env,
            plan.stubs,
            plan.watch,
            plan.receiver,
            plan.observe,
            probe.args,
            probe.kwargs,
            asdict(plan.check) if plan.check else None,
            [claim.quote, claim.kind, claim.scope, claim.property] if claim else None,
        ]
    )


def input_id(probe: Probe, function: str, claim: Claim) -> str:
    """Identify the verified call and check independently of its output and batch position."""
    return hashlib.sha256(identity(probe, function, claim).encode()).hexdigest()


def index(batch: Batch):
    claims = {c.id: c for c in batch.claims}
    for probe, pair in zip(batch.probes, batch.pairs, strict=True):
        yield (
            identity(probe, batch.functions[probe.plan.target], claims.get(probe.plan.claim_id)),
            probe,
            pair,
        )


def previous(rows: list[dict], old: str, new: str, explanation: str):
    batches, keys = [], set()
    for data in rows:
        batch = read(data, old, new, explanation, prior=keys)
        keys.update(key for key, _, _ in index(batch))
        batches.append(batch)
    return batches, keys


def available(batch: Batch, failures: list[dict]) -> Batch:
    """Remove blocked definitions and entry points before indexing a prior run."""
    if not failures:
        return batch
    blocked = {item["function"] for item in failures}
    denied = {key for key, name in batch.functions.items() if name in blocked}
    claims = [c for c in batch.claims if c.target not in denied]
    allowed = {c.id for c in claims}
    selected = Batch([], [], batch.functions, claims, batch.fields)
    for probe, pair in zip(batch.probes, batch.pairs, strict=True):
        p = probe.plan
        if p.target in denied or p.entry in blocked or (p.claim_id and p.claim_id not in allowed):
            continue
        selected.probes.append(probe)
        selected.pairs.append(pair)
    return selected


def for_fixes(batch: Batch, fixes: list[Claim], functions: dict[str, str], links=()) -> Batch:
    """Require an exact current anchor or a verified route for the specific call."""
    anchors = {(c.quote, functions[c.target]) for c in fixes if c.target in functions}
    ids = {c.id for c in fixes}
    claims = {c.id: c for c in batch.claims if c.kind == "fix"}
    selected = Batch([], [], batch.functions, [], ())
    retained = set()
    for probe, pair in zip(batch.probes, batch.pairs, strict=True):
        p = probe.plan
        claim = claims.get(p.claim_id)
        if not claim:
            continue
        source = batch.functions.get(claim.target)
        if (claim.quote, source) in anchors or any(
            link["claim_id"] in ids
            and link["quote"] == claim.quote
            and link["source"] == source
            and link["function"] == batch.functions[p.target]
            and input_id(probe, batch.functions[p.target], claim) in link["inputs"]
            for link in links
        ):
            retained.add(claim.id)
            selected.probes.append(probe)
            selected.pairs.append(pair)
    selected.claims = [c for c in claims.values() if c.id in retained]
    return selected


def combine(previous: list[Batch], current: Batch, counts: dict) -> Batch:
    """Retain the first run intact, then add distinct calls and independent checks."""
    if not previous:
        return current
    merged = Batch([], [], {}, [], ())
    functions, promises = {}, {}
    seen = set()
    for i, batch in enumerate([*previous, current], 1):
        prefix = f"prior{i}-" if i <= len(previous) else ""
        targets = {}
        for target, name in batch.functions.items():
            key = functions.setdefault(name, prefix + target)
            targets[target] = key
            merged.functions[key] = name
        ids = {}
        for c in batch.claims:
            key = replace(c, target=targets.get(c.target, prefix + c.target), id="")
            if key not in promises:
                promises[key] = prefix + c.id
                merged.claims.append(replace(key, id=promises[key]))
            ids[c.id] = promises[key]
        merged.fields = tuple(dict.fromkeys((*merged.fields, *batch.fields)))
        keys = set()
        kept = 0
        for key, probe, pair in index(batch):
            if key in seen:
                continue
            keys.add(key)
            p = probe.plan
            bound = replace(p, target=targets[p.target], claim_id=ids.get(p.claim_id))
            merged.probes.append(replace(probe, plan=bound))
            merged.pairs.append(replace(pair, name=prefix + pair.name))
            kept += 1
        seen.update(keys)
        counts[prefix.rstrip("-") or "current"] = {
            "retained": kept,
            "overlap": len(batch.pairs) - kept,
        }
    return merged
