"""Compare observed contents with an executable check and the original promise."""

from .console import printed_failure
from .normalize import NormalizedPair, timeout_side, unavailable, value
from .runner import outcome
from .schema import Check, Claim, Finding, Observation, Pair, Probe


def _equal(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _equal(actual[k], v) for k, v in expected.items()
        )
    if isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(
            _equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def _contains(actual, expected, text):
    if isinstance(expected, str):
        if isinstance(actual, str):
            return expected in actual
        return expected in text
    if isinstance(actual, (tuple, list)):
        return any(_equal(a, expected) for a in actual)
    if isinstance(expected, dict) and isinstance(actual, dict):
        return all(k in actual and _equal(actual[k], v) for k, v in expected.items())
    return _equal(actual, expected)


def failed_entry(data, adapter: str) -> bool:
    """Identify failed public requests or commands encoded in a successful observation."""
    if adapter not in {"http", "cli", "scenario"}:
        return False
    rows = data if isinstance(data, list) else [data]
    for row in rows:
        if not isinstance(row, dict):
            continue
        if adapter != "cli" and type(row.get("status")) is int and row["status"] >= 500:
            return True
        if adapter != "http" and row.get("exit_code") and ("stderr" in row or "stdout" in row):
            return True
        if (
            adapter != "http"
            and row.get("exit_code") == 0
            and any(printed_failure(row.get(key)) for key in ("stdout", "stderr"))
        ):
            return True
    return False


def equivalent(left: Observation, right: Observation) -> bool:
    """Compare like-typed structured values even if their key order differs."""
    if outcome(left) == outcome(right):
        return True
    if outcome(left)[0] != "stdout" or outcome(right)[0] != "stdout":
        return False
    a, b = (value(run["stdout"]) for run in (left, right))
    return isinstance(a, (dict, list, tuple)) and _equal(a, b)


def passes(check: Check, run: Observation, old: Observation, adapter: str = "direct") -> bool:
    """An exception is not successful evidence for a negative substring test."""
    if check.op == "unchanged":
        return equivalent(run, old)
    if outcome(run)[0] != "stdout":
        return False
    if check.op == "no_error":
        return not failed_entry(value(run["stdout"]), adapter) and not any(
            printed_failure(run.get(key)) for key in ("stdout", "captured_stdout", "stderr")
        )
    text = run["stdout"]
    actual = value(text)
    if check.op == "equals":
        return _equal(actual, check.value)
    if check.op in {"contains", "not_contains"}:
        return _contains(actual, check.value, text) == (check.op == "contains")
    raise ValueError(f"Unknown check: {check.op}")


def check_available(probe: Probe, pair: Pair) -> bool:
    """Masked data must not supply a success or a counterexample to a promise about it."""
    paths = getattr(pair, "masked_paths", ())
    check = probe.plan.check
    if not paths or not check or check.op in {"unchanged", "no_error"}:
        return True
    for path in paths:
        node = check.value
        for key in path:
            if (
                isinstance(node, dict)
                and key in node
                or (isinstance(node, (list, tuple)) and isinstance(key, int) and key < len(node))
            ):
                node = node[key]
            else:
                break
        else:
            return False
    old = pair.original.old[0]
    for raw, cleaned in ((pair.original.old, pair.old), (pair.original.new, pair.new)):
        passed = passes(check, cleaned[0], pair.old[0], probe.plan.adapter)
        if any(passed != passes(check, r, old, probe.plan.adapter) for r in raw):
            return False
    return True


def lost_text(probe: Probe, pair: Pair) -> str:
    """A promised presentation change can also discard previously visible input."""
    if probe.plan.observe != "stdout" or pair.new[0]["exit_code"]:
        return ""
    before, after = (value(r[0]["stdout"]) for r in (pair.old, pair.new))
    if not isinstance(before, str) or not isinstance(after, str):
        return ""
    for data in (*probe.args, *probe.kwargs.values()):
        if not isinstance(data, str):
            continue
        lines = [s.strip() for s in data.splitlines() if s.strip()]
        visible = [s for s in lines if s in before]
        missing = [s for s in visible if s not in after]
        if missing:
            return "部分输入行不再显示" if len(missing) < len(visible) else "输入内容不再显示"
    return ""


def compare(claim: Claim | None, probe: Probe, pair: Pair) -> Finding | None:
    """Return a candidate. Equal results require an independent control at batch review."""
    check = probe.plan.check
    absolute = bool(claim and claim.kind == "fix" and check and check.op != "unchanged")
    if unavailable(
        pair, getattr(pair, "function", "") or probe.plan.target or "", allow_partial=absolute
    ):
        return None
    if claim is not None and probe.plan.claim_id != claim.id:
        raise ValueError("Probe and claim do not match")
    old, new = pair.old[0], pair.new[0]
    if missing := timeout_side(pair):
        if missing == "new" or passes(check, new, old, probe.plan.adapter):
            return None
        return Finding("not_fixed", probe, pair, claim, "新版未通过承诺检查，旧版超时，对照缺失")
    changed = not equivalent(old, new)
    if claim and claim.kind == "fix":
        if check and check.op == "no_error":
            changed |= passes(check, old, old, probe.plan.adapter) != passes(
                check, new, old, probe.plan.adapter
            )
        # A declared field can itself be the subject of the check. Inspect it
        # before treating its removal during normalization as a failed fix.
        if (
            check
            and isinstance(pair, NormalizedPair)
            and pair.removed_fields
            and check.op in {"contains", "equals"}
            and not passes(check, pair.original.old[0], pair.original.old[0])
            and passes(check, pair.original.new[0], pair.original.old[0])
        ):
            if changed:
                return Finding("side_effect", probe, pair, claim, "新增字段之外的内容发生变化")
            return None
        if check and not passes(check, new, old, probe.plan.adapter):
            return Finding(
                "not_fixed", probe, pair, claim, "新版未通过承诺检查", needs_control=not changed
            )
        if not changed and (not check or check.op != "unchanged"):
            return Finding("not_fixed", probe, pair, claim, "修复前后结果相同", needs_control=True)
        loss = lost_text(probe, pair)
        if changed and loss:
            return Finding("side_effect", probe, pair, claim, loss)
        return None
    if not changed:
        return None
    reason = lost_text(probe, pair)
    if not reason and claim:
        reason = "声明保持不变的结果发生变化"
    return Finding("side_effect", probe, pair, claim, reason)
