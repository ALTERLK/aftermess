"""Link local examples to a particular correction without regenerating their inputs."""

import json
from collections import defaultdict
from dataclasses import asdict, replace

from . import model
from .schema import parse_plans


def _compact(value):
    """Send an exact count for repeated characters in length-boundary examples."""
    if isinstance(value, str) and len(value) > 256 and value.count(value[0]) == len(value):
        return {"$repeat": value[0], "length": len(value)}
    if isinstance(value, list):
        return [_compact(item) for item in value]
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items()}
    return value


def _batches(examples):
    seen = set()
    batch = {}
    size = 0
    for p in examples:
        row = _compact(
            {
                key: value
                for key, value in asdict(p).items()
                if key not in {"target", "origin", "claim_id", "check", "decision", "mutations"}
            }
        )
        key = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if key in seen:
            continue
        seen.add(key)
        if batch and (len(batch) >= 24 or size + len(key) > 24_000):
            yield batch
            batch, size = {}, 0
        batch[f"i{len(seen)}"] = (p, row)
        size += len(key)
    if batch:
        yield batch


def _checked(row, batch, claims):
    if not isinstance(row, dict) or set(row) != {"input", "claim_id", "check"}:
        raise ValueError("Expected only input, claim_id and check")
    key = row["input"]
    if not isinstance(key, str) or key not in batch:
        raise ValueError("Unknown local input")
    original, _ = batch[key]
    ref = {"target": original.target, "claim_id": row["claim_id"], "check": row["check"]}
    (link,) = parse_plans({"plans": [ref]}, claims=claims)
    if not link.claim_id or not link.check or link.check.op == "unchanged":
        raise ValueError("Expected a correction and a check of the repaired outcome")
    return replace(original, claim_id=link.claim_id, check=link.check)


def bind(ctx, claims, examples, *, provider, cache_dir, issues):
    """Only a verified fix on the same existing target can authorize a local example."""
    targets = {t.id: t for t in ctx.targets if t.old}
    by_target = defaultdict(list)
    for c in claims:
        if c.kind == "fix" and c.target in targets:
            by_target[c.target].append(c)
    candidates = defaultdict(list)
    for p in examples:
        if p.target in by_target and not p.claim_id:
            candidates[p.target].append(p)
    for key, group in candidates.items():
        target = targets[key]
        active = by_target[key]
        for batch in _batches(group):
            payload = {
                "claims": [asdict(c) for c in active],
                "function": {
                    "id": key,
                    "name": target.function,
                    "old_signature": target.old.signature,
                    "new_signature": target.new.signature if target.new else None,
                },
                "inputs": {k: row for k, (_, row) in batch.items()},
            }
            data = model.request_json(
                model.prompt("bind_fixes"), payload, provider=provider, cache_dir=cache_dir
            )
            if set(data) != {"bindings"} or not isinstance(data["bindings"], list):
                if issues is None:
                    raise ValueError("Expected a list of input bindings")
                issues.append({"stage": "binding", "target": key, "error": "Invalid binding list"})
                continue
            for row in data["bindings"]:
                try:
                    yield _checked(row, batch, active)
                except ValueError as exc:
                    if issues is None:
                        raise
                    issues.append({"stage": "binding", "target": key, "error": str(exc)})
