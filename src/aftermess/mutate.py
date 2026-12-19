"""Expand a plan into the seed and independent, deterministic input variants."""

import json
import logging
import re
from copy import deepcopy
from dataclasses import replace

from .schema import Mutation, Plan, Probe

_PROGRAM = re.compile(r'(?P<path>[^"\r\n]+?\.(?:exe|bat|cmd|com))(?=\s|$)', re.IGNORECASE)


def _quote_path(text: str) -> str:
    """Quote the program in a command, preserving any trailing arguments."""
    if text.startswith('"'):
        return text
    match = _PROGRAM.match(text)
    end = match.end() if match else len(text)
    if not match and re.match(r"^[\w.-]+\s", text):
        end = len(text.split(maxsplit=1)[0])
    return '"' + text[:end] + '"' + text[end:]


def _spaced_path(text: str) -> str:
    """Keep the argument tail intact, changing only the program's directory."""
    match = _PROGRAM.match(text) or re.match(r'"([^"]+)"|\S+', text)
    if not match:
        return text
    name = match.group().strip('"')
    if not any(c.isspace() for c in name):
        head, slash, tail = name.replace("\\", "/").rpartition("/")
        separator = "\\" if "\\" in name else "/"
        name = (head + slash + "sample folder/" + tail).replace("/", separator)
    return f'"{name}"' + text[match.end() :]


def _line(text: str, op: str) -> str:
    if op in {"quote_path", "spaced_path"}:
        raw = text.lstrip()
        if not raw:
            return text
        fn = _quote_path if op == "quote_path" else _spaced_path
        return text[: len(text) - len(raw)] + fn(raw)
    if op == "space":
        return f" {text} "
    if op == "quote":
        return f'"{text}"'
    if op == "escape":
        return json.dumps(text, ensure_ascii=False)[1:-1]
    if op == "upper":
        return text.upper()
    if op == "lower":
        return text.lower()
    raise ValueError(f"Unknown mutation: {op}")


def _rotate_leaders(text: str) -> str:
    """Pair each record's payload with the next record's leading token."""
    token = re.compile(r"^([^\S\r\n]*)([\w.-]+)(?=[ \t]+\S)", re.MULTILINE)
    heads = [m[2] for m in token.finditer(text)]
    if len(set(heads)) < 2:
        return text
    rotated = iter(heads[1:] + heads[:1])
    return token.sub(lambda m: m[1] + next(rotated), text)


def _change(value: object, op: str) -> object:
    if op == "nest":
        return {"details": value}
    if not isinstance(value, str):
        raise ValueError(f"{op} requires a string")
    if op == "rotate_leaders":
        return _rotate_leaders(value)
    if "\r" not in value and "\n" not in value:
        return _line(value, op)
    # A script is one scenario. Keep blank lines, CRLF and the final newline.
    parts = re.split(r"(\r\n|\r|\n)", value)
    return "".join(
        _line(part, op) if i % 2 == 0 and part.strip() else part for i, part in enumerate(parts)
    )


class _MissingSlot(ValueError):
    """A syntactically valid path has no corresponding value in this input."""


def _apply(inputs: dict, mutation: Mutation, *, sequence: bool) -> None:
    parent = inputs
    try:
        *prefix, last = mutation.parts()
        if sequence and (
            prefix[:1] != ["args"] or len(prefix) < 3 or prefix[2] not in ("args", "kwargs")
        ):
            raise ValueError("Select a sequence step argument")
        for part in prefix:
            parent = parent[part]
            if not isinstance(parent, (list, dict)):
                raise TypeError
        parent[last] = _change(parent[last], mutation.op)
    except (IndexError, KeyError, TypeError) as exc:
        raise _MissingSlot(f"Missing mutation path: {mutation.path}") from exc
    if sequence:
        for i, step in enumerate(inputs["args"]):
            if i == prefix[1]:
                continue
            # Heterogeneous steps may omit the selected slot.
            try:
                slot = step
                for part in prefix[2:]:
                    slot = slot[part]
                if isinstance(slot, (list, dict)) and (
                    isinstance(slot[last], str) or mutation.op == "nest"
                ):
                    slot[last] = _change(slot[last], mutation.op)
            except (KeyError, IndexError, TypeError):
                continue


def strings(value, path):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from strings(child, f"{path}[{i}]")
    elif isinstance(value, dict):
        for key, child in value.items():
            if key.isidentifier():
                yield from strings(child, f"{path}.{key}" if path else key)


def scenario(plan: Plan) -> Plan:
    """Add local variants even if a multi-step example came without mutations."""
    sequence = plan.adapter == "sequence"
    steps = plan.args if sequence else [{"args": plan.args, "kwargs": plan.kwargs}]
    slots = {}
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        for root, kind in (("args", list), ("kwargs", dict)):
            if not isinstance(step.get(root), kind):
                continue
            for key, text in strings(step[root], root):
                slots.setdefault(key, []).append((i, text))
    mutations = list(plan.mutations)
    for key, values in slots.items():
        lines = [line.strip() for _, s in values for line in s.splitlines() if line.strip()]
        if len(lines) < 2 or (
            len(set(lines)) < 2 and all(len(v.splitlines()) == 1 for _, v in values)
        ):
            continue
        path = f"args[{values[0][0]}].{key}" if sequence else key
        ops = ["space", "quote"]
        if any(_rotate_leaders(v) != v for _, v in values):
            ops.append("rotate_leaders")
        if any(_PROGRAM.match(line.strip('"')) or re.match(r"^\S+\s+[-/]", line) for line in lines):
            ops.extend(("quote_path", "spaced_path"))
        mutations.extend(Mutation(path, op) for op in ops)
    return replace(plan, mutations=tuple(dict.fromkeys(mutations)))


def containers(plan: Plan):
    """Move one level into or out of a serialized example, keeping its content."""
    if plan.adapter == "sequence":
        return
    for field, values in (("args", plan.args), ("kwargs", plan.kwargs)):
        for key, value in enumerate(values) if isinstance(values, list) else values.items():
            if not isinstance(value, str) or not value.strip().startswith(("{", "[")):
                continue
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                continue
            if not isinstance(parsed, (dict, list)) or not parsed:
                continue
            forms = ["[" + value + "]"]
            if len(parsed) == 1:
                child = next(iter(parsed.values())) if isinstance(parsed, dict) else parsed[0]
                if isinstance(child, str):
                    forms.append(child)
                elif isinstance(child, (dict, list)):
                    forms.append(json.dumps(child, ensure_ascii=False))
            for form in forms:
                varied = values.copy()
                varied[key] = form
                yield replace(plan, **{field: varied}, origin="container:" + plan.origin)


def expand(plan: Plan, *, issues: list[dict] | None = None) -> list[Probe]:
    """Return the seed first. Skip duplicates and no-ops without combining changes."""
    probes = []
    seen = set()
    missing = set()
    for mutation in (None, *plan.mutations):
        inputs = {"args": [deepcopy(a) for a in plan.args], "kwargs": deepcopy(plan.kwargs)}
        if mutation is not None:
            try:
                _apply(inputs, mutation, sequence=plan.adapter == "sequence")
            except _MissingSlot as exc:
                missing.add(mutation)
                logging.getLogger(__name__).warning("%s", exc)
                if issues is not None:
                    issues.append(
                        dict(
                            stage="mutation",
                            error=str(exc),
                            target=plan.target,
                            claim_id=plan.claim_id,
                            path=mutation.path,
                            op=mutation.op,
                        )
                    )
                continue
        key = json.dumps(inputs, sort_keys=True, allow_nan=False)
        if key not in seen:
            seen.add(key)
            probes.append(Probe(plan=plan, mutation=mutation, **inputs))
    if missing:
        plan = replace(plan, mutations=tuple(m for m in plan.mutations if m not in missing))
        return [replace(p, plan=plan) for p in probes]
    return probes


def multiline_variants(plans):
    """Exercise line boundaries on free text passed to output functions at real call sites."""
    for plan in plans:
        if (
            plan.observe != "stdout"
            or plan.adapter not in ("direct", "public")
            or "replay:" not in plan.origin
            or plan.claim_id
        ):
            continue
        for field in ("args", "kwargs"):
            values = getattr(plan, field)
            for key, text in enumerate(values) if isinstance(values, list) else values.items():
                if (
                    not isinstance(text, str)
                    or len(text) > 512
                    or len(text.splitlines()) != 1
                    or len(text.split()) < 2
                    or text.endswith(("\r", "\n"))
                ):
                    continue
                changed = values.copy()
                changed[key] = text + "\ncontinued"
                yield replace(plan, **{field: changed}, origin="lines:" + plan.origin, mutations=())


def header_variants(plans):
    """Exercise a high byte on each observed HTTP header without changing other inputs."""
    seen = set()
    for plan in plans:
        if plan.adapter not in {"http", "scenario"} or plan.watch or plan.observe != "return":
            continue
        for index, step in enumerate(plan.args):
            if not isinstance(step, dict):
                continue
            if plan.adapter == "scenario" and step.get("op") != "http":
                continue
            req = step if plan.adapter == "http" else step.get("request")
            if not isinstance(req, dict) or not isinstance(req.get("headers"), dict):
                continue
            for name, val in req["headers"].items():
                if not isinstance(val, str) or not val.isascii() or not isinstance(name, str):
                    continue
                key = (
                    plan.entry or str(step.get("entry")),
                    str(req.get("method")),
                    str(req.get("path")),
                    name.casefold(),
                )
                if key in seen:
                    continue
                seen.add(key)
                args = [deepcopy(a) for a in plan.args]
                item = args[index] if plan.adapter == "http" else args[index]["request"]
                item["headers"][name] = val + "é"
                yield replace(
                    plan,
                    args=args,
                    mutations=(),
                    origin="header:" + name.casefold(),
                    claim_id=None,
                    check=None,
                    decision="",
                )
