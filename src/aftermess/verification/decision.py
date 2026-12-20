"""Mechanical evidence gates. Scope review can veto a candidate, never add one."""

from .. import cards
from ..normalize import failure_signature
from . import interfaces
from ._worker import has_block_message

BLOCKED = "无法评估：离线保护拦截"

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


def offline_blocked(result):
    fields = (
        "exception",
        "message",
        "stdout",
        "stderr",
        "tail",
        "return",
        "return_value",
        "result",
        "value",
    )
    return bool(result.get("offline_blocked")) or has_block_message(
        tuple(result.get(k) for k in fields)
    )


def intercepted(row):
    return any(
        offline_blocked(r)
        for r in (row.get("new", {}), row.get("old", {}), *row.get("repeats", ()))
    )


def environment_failure(result):
    return result.get("exception") in _ENVIRONMENT or offline_blocked(result)


def reached(result, path):
    return any(b[0] == path for b in result["blocks"]) or (
        result["changed_frame"] and any(f["file"] == path for f in result.get("frames", []))
    )


def mark_absence(old, new, path, before, after, test=None):
    """Recognize a missing target only when the new run actually entered it."""
    missing = old.get("missing")
    if old["status"] not in ("invalid", "failed") or offline_blocked(old):
        return
    if not missing:
        interface = interfaces.match(old, new, path, before, after, test)
        if interface:
            old.update(status="不存在", absent_target=interface, absent_interface=True)
        return
    module = after.modules[path]
    entered = new.get("entered", {}).get(path, ())
    added = {
        name
        for name, line in after.symbols[path].items()
        if line in entered and name not in before.symbols.get(path, {})
    }
    name = missing.get("symbol")
    if name and name not in added:
        for alias, file in old.get("import_files", {}).items():
            if file == path and name.startswith(alias + "."):
                name = module + name[len(alias) :]
                break
    if "member" in missing and module in old["imports"]:
        name = module + "." + missing["member"]
    if name not in added:
        # A newly introduced module may fail before the individual symbol is resolved.
        package = missing.get("module", name)
        if not (
            package
            and (module == package or module.startswith(package + "."))
            and module not in before.modules.values()
            and path not in before.modules
        ):
            return
        name = module
    old.update(status="不存在", absent_target=name)


def comparable(row):
    return (
        row.get("stable")
        and not intercepted(row)
        and "old" in row
        and row["old"]["status"] in ("passed", "failed", "不存在")
    )


def _same(left, right):
    return failure_signature(left, "test") == failure_signature(right, "test")


def _shared_entry(control, row, additions):
    """A missing auxiliary import can differ even when both tests call the same target."""
    target = row["target"]
    if not additions or target not in additions:
        return False
    path, line = additions[target]
    if any(case["hypothesis"]["file"] != path for case in (control, row)):
        return False
    if line not in control["new"].get("entered", {}).get(path, ()):
        return False
    name = target.removeprefix(path + ":").rsplit(".", 1)[-1]
    return all(
        line in run.get("entered", {}).get(path, ())
        and any(
            frame["file"] == path and frame["function"] == name for frame in run.get("frames", ())
        )
        for run in (row["new"], *row["repeats"])
    )


def qualify(row, controls, additions=None):
    """Return a reason for exclusion, or an empty string for a reviewable failure."""
    hypothesis = row["hypothesis"]
    new, old = row["new"], row["old"]
    if intercepted(row):
        return BLOCKED
    if not row["stable"]:
        return "新版失败不稳定"
    if not comparable(row):
        return "旧版无可比较结果"
    if new["status"] != "failed":
        return "新版已通过"
    if hypothesis["kind"] == "gap":
        if hypothesis["claim"] not in controls:
            return "缺少同一承诺的修复对照"
        control = controls[hypothesis["claim"]]
        added = control["old"].get("absent_target")
        if added or old.get("absent_target"):
            if not added or not old.get("absent_target"):
                return "缺少同一新增目标的通过对照"
            if environment_failure(new) or not new.get("project_error"):
                return "新增目标未在项目代码中失败"
            if added != old["absent_target"]:
                if old.get("absent_interface") or control["old"].get("absent_interface"):
                    return "缺少同一新增接口的通过对照"
                if not _shared_entry(control, row, additions):
                    return "缺少同一新增目标的通过对照"
                row["control_target"] = row["target"]
        row["control"] = control["hypothesis"]["id"]
    elif old["status"] == "不存在":
        return "新增目标缺少通过的核心对照"
    elif old["status"] == "failed" and _same(new, old):
        if environment_failure(new):
            return "两版出现相同环境错误"
        if not row["assertion"]:
            return "两版相同失败，未直接断言承诺"
        row["needs_direct_check"] = True
    return ""


def candidates(rows, additions=None):
    controls = {
        r["hypothesis"]["claim"]: r
        for r in rows
        if comparable(r)
        and r["hypothesis"]["kind"] == "core"
        and r["new"]["status"] == "passed"
        and (
            r["old"]["status"] == "不存在"
            or r["old"]["status"] == "failed"
            and not environment_failure(r["old"])
        )
    }
    interfaces_by_claim = {
        (r["hypothesis"]["claim"], r["old"]["absent_target"]): r
        for r in rows
        if r["hypothesis"]["kind"] == "core"
        and comparable(r)
        and r["new"]["status"] == "passed"
        and r["old"].get("absent_interface")
    }
    pending = []
    for row in rows:
        if "old" not in row:
            continue
        claim = row["hypothesis"]["claim"]
        match = interfaces_by_claim.get((claim, row["old"].get("absent_target")))
        reason = qualify(row, {claim: match} if match else controls, additions)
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
        **({"control_target": row["control_target"]} if "control_target" in row else {}),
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
