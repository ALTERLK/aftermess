"""Mechanical evidence gates. Scope review can veto a candidate, never add one."""

from .. import cards
from ..normalize import failure_signature

_ENVIRONMENT = {
    "FileNotFoundError",
    "ImportError",
    "ModuleNotFoundError",
    "ConnectionError",
    "PermissionError",
    "TimeoutError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "BrokenPipeError",
    "TimeoutExpired",
}


def environment_failure(result):
    return result.get("exception") in _ENVIRONMENT


def reached(result, path):
    return any(b[0] == path for b in result["blocks"]) or (
        result["changed_frame"] and any(f["file"] == path for f in result.get("frames", []))
    )


def _same(left, right):
    return failure_signature(left, "test") == failure_signature(right, "test")


def qualify(row, controls):
    """Return a reason for exclusion, or an empty string for a reviewable failure."""
    hypothesis = row["hypothesis"]
    new, old = row["new"], row["old"]
    if not row["stable"]:
        return "新版失败不稳定"
    if old["status"] not in ("passed", "failed"):
        return "旧版无可比较结果"
    if new["status"] != "failed":
        return "新版已通过"
    if hypothesis["kind"] == "gap":
        if hypothesis["claim"] not in controls:
            return "缺少同一承诺的修复对照"
        row["control"] = controls[hypothesis["claim"]]
    elif old["status"] == "failed" and _same(new, old):
        if environment_failure(new):
            return "两版出现相同环境错误"
        if not row["assertion"]:
            return "两版相同失败，未直接断言承诺"
        row["needs_direct_check"] = True
    return ""


def candidates(rows):
    comparable = [r for r in rows if "old" in r and r.get("stable")]
    controls = {
        r["hypothesis"]["claim"]: r["hypothesis"]["id"]
        for r in comparable
        if r["hypothesis"]["kind"] == "core"
        and r["new"]["status"] == "passed"
        and r["old"]["status"] == "failed"
        and not environment_failure(r["old"])
    }
    pending = []
    for row in rows:
        if "old" not in row:
            continue
        reason = qualify(row, controls)
        if reason:
            row["reason"] = reason
        else:
            pending.append(row)
    return pending


def _card(row, revisions):
    h, test = row["hypothesis"], row["test"]
    used = sorted(row["new"]["stubs"].keys() | row["old"]["stubs"].keys())
    node = (test["path"] + "::" + test["name"]).replace("'", "''")
    return {
        "kind": "not_fixed",
        "probe": h["id"],
        "function": row["target"],
        "description": "修复未覆盖" + (" · 使用替身" if used else ""),
        "quote": h["quote"],
        "hypothesis": h,
        "input": test,
        "stubs": used,
        "control": row.get("control"),
        "review": row["review"],
        "reproduce": {
            side: {"revision": revision.sha, "command": f"python -m pytest '{node}'"}
            for side, revision in zip(("old", "new"), revisions, strict=True)
        },
        "old": row["old"],
        "new": row["new"],
    }


def select(pending, reviews, revisions):
    """Use the first core example for each stable failure and attach matching gaps."""
    answers = {}
    for review in reviews if isinstance(reviews, list) else []:
        if isinstance(review, dict) and isinstance(review.get("id"), str):
            key = review["id"]
            answers[key] = review if key not in answers else {}
    chosen = {}
    for row in pending:
        ident = row["hypothesis"]["id"]
        review = row["review"] = answers.get(ident, {})
        if not (
            review.get("checks_claim") is True
            and review.get("within_scope") is True
            and (not row.get("needs_direct_check") or review.get("direct_assertion") is True)
        ):
            row["reason"] = "承诺范围审查未通过"
            continue
        key = cards.failure_key(row["target"], [row["new"], *row["repeats"]], "test")
        if key is None:
            row["reason"] = "缺少稳定失败签名"
        elif key in chosen:
            row["reason"] = "同源"
            chosen[key].setdefault("same_origin", []).append(
                {
                    "status": "同源",
                    "probe": ident,
                    "input": row["test"],
                    "hypothesis": row["hypothesis"],
                }
            )
        elif len(chosen) < 3:
            row["reason"] = "出卡"
            chosen[key] = _card(row, revisions)
        else:
            row["reason"] = "达到卡片上限"
    return list(chosen.values())
