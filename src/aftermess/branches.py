"""Ask for a second input at a concrete decision, using only related entry points."""

import ast
import re
import textwrap
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace

from . import entrypoints, model, mutate, resources
from .schema import Mutation, parse_plans, plan_rows


def _decides(target):
    node = ast.parse(textwrap.dedent(target.new.source))
    for expr in ast.walk(node):
        if isinstance(expr, (ast.Compare, ast.If, ast.IfExp, ast.Match, ast.ExceptHandler)):
            return True
        if isinstance(expr, ast.Call) and ast.unparse(expr.func).split(".")[-1] in {
            "get",
            "split",
            "rsplit",
            "partition",
            "splitlines",
            "match",
            "search",
            "fullmatch",
            "startswith",
            "endswith",
            "isinstance",
            "find",
            "sub",
        }:
            return True
    return False


def links(ctx):
    """Resolve callers from the locations indexed in the new revision."""
    spans = defaultdict(list)
    edges = defaultdict(set)
    callers_of = defaultdict(set)
    line_parsers = set()
    handlers = defaultdict(set)
    dispatches = defaultdict(set)
    methods = {(t.new.file, t.function): t.id for t in ctx.targets if t.new}
    for t in ctx.targets:
        if t.new:
            tree = ast.parse(textwrap.dedent(t.new.source)).body[0]
            last = t.new.line + tree.end_lineno - tree.lineno
            spans[t.new.file].append((t.new.line, last, t.id))
            # A constant used in a dispatch table and as a call selector links
            # an entry point to the handler even without a direct method call.
            owner = t.function.rpartition(".")[0]
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "splitlines"
                ):
                    line_parsers.add(t.id)
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values, strict=True):
                        if isinstance(key, ast.Attribute) and isinstance(value, ast.Attribute):
                            handler = methods.get((t.new.file, f"{owner}.{value.attr}"))
                            if handler and ast.unparse(value.value) == "self":
                                handlers[t.new.file, ast.unparse(key)].add(handler)
                if (
                    isinstance(node, ast.Call)
                    and node.args
                    and isinstance(node.args[0], ast.Attribute)
                ):
                    dispatches[t.new.file, ast.unparse(node.args[0])].add(t.id)
    for key, ids in handlers.items():
        for entry in dispatches[key]:
            for handler in ids - {entry}:
                edges[entry].add(handler)
                edges[handler].add(entry)
    for t in ctx.targets:
        for site in t.call_sites:
            if site.revision != ctx.new:
                continue
            callers = [
                (end - start, owner)
                for start, end, owner in spans[site.file]
                if start <= site.line <= end
            ]
            if callers:
                shortest = min(callers)[0]
                for size, owner in callers:
                    if size != shortest or owner == t.id:
                        continue
                    edges[owner].add(t.id)
                    edges[t.id].add(owner)
                    callers_of[t.id].add(owner)
    return edges, callers_of, line_parsers


def _excerpt(text):
    if len(text) <= 3600:
        return text
    return text[:2400] + "\n...\n" + text[-1200:]


def _function(t, old):
    sites = (*t.tests, *t.call_sites)

    def uses(previous):
        examples = dict.fromkeys(
            c.expression[:300] for c in sites if (c.revision == old) == previous
        )
        return list(examples)[:8]

    return {
        "id": t.id,
        "function": t.function,
        "old_signature": t.old.signature if t.old else None,
        "old_source": _excerpt(t.old.source) if t.old else None,
        "new_source": _excerpt(t.new.source),
        "constants": list(t.constants),
        "old_examples": uses(True),
        "new_examples": uses(False),
    }


def requests(ctx, claims, *, graph=None):
    """Keep this pass separate so changing it never invalidates the initial plan cache."""
    if not claims:
        return
    targets = {t.id: t for t in ctx.targets if t.new}
    if graph is None:
        graph, _, _ = links(ctx)
    functions = {k: _function(t, ctx.old) for k, t in targets.items()}
    decisions = {k for k, t in targets.items() if _decides(t)}
    rows, included = [], {}
    for claim in claims:
        key = claim.target
        if key not in targets:
            continue
        direct = graph[key] & targets.keys()
        if not decisions.intersection({key, *direct}):
            continue
        indirect = {i for k in direct for i in graph[k] if i in decisions} - direct - {key}

        def order(i):
            t = targets[i]
            return (not bool(t.old), len(t.new.source), i)

        entries = [key, *sorted(direct, key=order)[:6], *sorted(indirect, key=order)[:3]]
        if rows and (len(rows) >= 5 or len(included.keys() | set(entries)) > 12):
            yield {"claims": rows, "functions": list(included.values())}
            rows, included = [], {}
        rows.append({**asdict(claim), "entries": entries})
        for entry in entries:
            included[entry] = functions[entry]
    if rows:
        yield {"claims": rows, "functions": list(included.values())}


def _parse(raw, allowed, functions, claims, issues=None):
    if not isinstance(raw, dict):
        raise ValueError("Expected a branch plan")
    row = raw.copy()
    claim_id = row.get("claim_id")
    if not isinstance(claim_id, str) or claim_id not in allowed:
        raise ValueError("Unknown branch claim")
    entry = row.get("target", claims[claim_id].target)
    if entry not in allowed[claim_id]:
        raise ValueError("Unrelated branch entry or decision")
    # Missing evidence does not authorize a source citation. Keep the input
    # under the same target and check constraints as a regular claim plan.
    routed = replace(claims[claim_id], target=entry)
    if "decision" not in row:
        if issues is not None:
            issues.append(
                dict(
                    stage="branch",
                    error="Missing decision, using ordinary claim input",
                    target=entry,
                    claim_id=claim_id,
                )
            )
        (item,) = parse_plans({"plans": [row]}, claims=[routed], targets=functions, issues=issues)
        return mutate.expand(item, issues=issues)[0].plan
    evidence = row.pop("decision")
    if not isinstance(evidence, dict) or set(evidence) != {"quote", "target"}:
        raise ValueError("Malformed branch decision")
    site = evidence["target"]
    if site not in allowed[claim_id]:
        raise ValueError("Unrelated branch entry or decision")
    fn = functions[site]
    quote = evidence["quote"]
    if (
        not isinstance(quote, str)
        or not quote.strip()
        or not any(quote in source for source in [fn["new_source"], *fn["constants"]])
    ):
        raise ValueError("Decision quote not found in new code")
    (item,) = parse_plans({"plans": [row]}, claims=[routed], targets=functions, issues=issues)
    item = mutate.expand(item, issues=issues)[0].plan
    return replace(item, origin=f"branch:{site}", decision=quote)


def _line_callers(target, entries, functions, callers, line_parsers):
    """Trace a new per-line decision to callers that accept a complete document."""
    queue = [(target, False)]
    visited = set()
    while queue:
        child, by_line = queue.pop()
        if child in visited:
            continue
        visited.add(child)
        by_line = by_line or child in line_parsers
        for entry in entries:
            if entry in visited or entry not in callers[child]:
                continue
            caller = functions[entry]
            split = by_line or entry in line_parsers
            if caller["old_signature"] and split:
                yield entry
            elif not caller["old_signature"]:
                queue.append((entry, split))


def _scenarios(item, replays, allowed, functions, callers, line_parsers):
    """Reuse a real caller's argument structure instead of testing only a new helper."""
    if (
        functions[item.target]["old_signature"]
        or item.adapter != "direct"
        or len(item.args) != 1
        or not isinstance(item.args[0], str)
    ):
        return
    value = item.args[0]
    for entry in _line_callers(
        item.target, allowed[item.claim_id], functions, callers, line_parsers
    ):
        for example in replays:
            if example.target != entry or example.adapter != "direct":
                continue
            data = deepcopy({"args": example.args, "kwargs": example.kwargs})
            slots = [(path, s) for path, s in mutate.strings(data, "") if len(s.splitlines()) > 1]
            if len(slots) != 1:
                continue
            path, template = slots[0]
            # Substitute a whole document, or put a single record back in its frame.
            if len(value.splitlines()) > 1:
                text = value
            else:
                text = re.sub(r"^[^\r\n]+", lambda _: value, template, count=1)
            step = Mutation(path, "space")
            *prefix, leaf = step.parts()
            slot = data
            for s in prefix:
                slot = slot[s]
            slot[leaf] = text
            yield replace(
                example,
                **data,
                origin=f"caller:{item.target}:{example.origin}",
                decision=item.decision,
                claim_id=item.claim_id,
                check=item.check,
                mutations=tuple(
                    Mutation(path, m.op) for m in item.mutations if m.path == "args[0]"
                ),
            )
            break


def plan(ctx, claims, *, provider, cache_dir, issues):
    if not claims:
        return
    graph, callers, line_parsers = links(ctx)
    by_id = {c.id: c for c in claims}
    for payload in requests(ctx, claims, graph=graph):
        public = entrypoints.describe(ctx.entries, {f["id"] for f in payload["functions"]})
        keys = {f["id"] for f in payload["functions"]}
        payload["catalog"] = resources.describe(ctx, [t for t in ctx.targets if t.id in keys])
        if public:
            payload["public_entries"] = public
        data = model.request_json(
            model.prompt("generate_branches"), payload, provider=provider, cache_dir=cache_dir
        )
        allowed = {c["id"]: c["entries"] for c in payload["claims"]}
        functions = {f["id"]: f for f in payload["functions"]}
        for raw in plan_rows(data, issues):
            try:
                item = _parse(raw, allowed, functions, by_id, issues)
                yield item
                yield from _scenarios(item, ctx.replays, allowed, functions, callers, line_parsers)
            except ValueError as exc:
                if issues is None:
                    raise
                issues.append({"stage": "branch", "error": str(exc), "plan": raw})
