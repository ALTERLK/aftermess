"""Expand a plan into the seed and independent, deterministic input variants."""

import json
import re
from copy import deepcopy

from .schema import Mutation, Plan, Probe

_PROGRAM = re.compile(r'(?P<path>[^"\r\n]+?\.(?:exe|bat|cmd|com))(?=\s|$)', re.IGNORECASE)


def _quote_path(text: str) -> str:
    """Quote the program in a command, preserving any trailing arguments."""
    if text.startswith('"'):
        return text
    match = _PROGRAM.match(text)
    end = match.end() if match else len(text)
    return '"' + text[:end] + '"' + text[end:]


def _change(value: object, op: str) -> object:
    if op == "nest":
        return {"details": value}
    if not isinstance(value, str):
        raise ValueError(f"{op} requires a string")
    match op:
        case "space":
            return f" {value} "
        case "quote":
            return f'"{value}"'
        case "quote_path":
            return _quote_path(value)
        case "upper":
            return value.upper()
        case "lower":
            return value.lower()
        case "escape":
            return json.dumps(value, ensure_ascii=False)[1:-1]
        case _:
            raise ValueError(f"Unknown mutation: {op}")


def _apply(inputs: dict, mutation: Mutation) -> None:
    parent = inputs
    try:
        *prefix, last = mutation.parts()
        for part in prefix:
            parent = parent[part]
            if not isinstance(parent, (list, dict)):
                raise TypeError
        parent[last] = _change(parent[last], mutation.op)
    except (IndexError, KeyError, TypeError) as exc:
        raise ValueError(f"Invalid mutation path: {mutation.path}") from exc


def expand(plan: Plan) -> list[Probe]:
    """Return the seed first. Skip duplicates and no-ops without combining changes."""
    probes = []
    seen = set()
    for mutation in (None, *plan.mutations):
        inputs = deepcopy({"args": plan.args, "kwargs": plan.kwargs})
        if mutation is not None:
            _apply(inputs, mutation)
        key = json.dumps(inputs, sort_keys=True, allow_nan=False)
        if key not in seen:
            seen.add(key)
            probes.append(Probe(plan=plan, mutation=mutation, **inputs))
    return probes
