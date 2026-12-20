"""Turn executed review tests into a short checklist for the person reviewing a change.

The checklist never states that a change is wrong. It lists concrete scenarios where the
new revision does not behave the way a sentence of the explanation says, with the
observed results of both revisions, and leaves the judgment to the reader.
"""

from __future__ import annotations

import json
from pathlib import Path

from .normalize import failure_signature

# Rows the engine already found unusable as evidence.
_UNUSABLE = {
    "测试自身问题",
    "测试超时",
    "新版失败不稳定",
    "旧版无可比较结果",
    "无法评估：离线保护拦截",
}

DIFFERS = "与说法不符"
CONFIRMED = "按说法生效"
UNCHANGED = "两版都符合"

# Ordering inside the "does not match" group, strongest first.
_TIERS = (
    ("改动后不再成立", "旧版符合这句说法，新版不符合"),
    ("新版行为变了，但仍和说法不符", "两版都不符合，新版的结果和旧版不同"),
    ("说法没有做到，两版结果相同", "这次改动没有改变这个场景的行为"),
)


def _status(run: dict) -> str:
    return run.get("status", "") if isinstance(run, dict) else ""


def _usable(row: dict) -> bool:
    if "old" not in row or "new" not in row or row.get("reason") in _UNUSABLE:
        return False
    if not row.get("stable", True):
        return False
    return _status(row["old"]) in ("passed", "failed", "不存在") and _status(row["new"]) in (
        "passed",
        "failed",
    )


def _summary(run: dict) -> str:
    """One readable line describing how a single test run ended."""
    status = _status(run)
    if status == "passed":
        return "通过"
    if status == "不存在":
        return "旧版没有这个目标"
    text = run.get("message") or run.get("exception") or ""
    if not text:
        tail = run.get("tail") or ""
        text = next((line.strip() for line in tail.splitlines() if line.strip()), "")
    first = next((part for part in str(text).splitlines() if part.strip()), "")
    line = " ".join(first.split())
    return "失败：" + (line[:157] + "..." if len(line) > 160 else line)


def _tier(row: dict) -> int:
    old = row["old"]
    if _status(old) == "passed":
        return 0
    if _status(old) == "failed" and failure_signature(old, "test") == failure_signature(
        row["new"], "test"
    ):
        return 2
    return 1


def _command(test: dict) -> str:
    node = (test["path"] + "::" + test["name"]).replace("'", "''")
    return f"python -m pytest '{node}'"


def _item(row: dict, revisions: dict) -> dict:
    h, test = row["hypothesis"], row["test"]
    tier = _tier(row) if _status(row["new"]) == "failed" else None
    item = {
        "id": h["id"],
        "claim": " ".join(h.get("quote", "").split()),
        "scenario": h.get("scenario") or h.get("input", ""),
        "expected": h.get("expected", ""),
        "target": row.get("target", ""),
        "old": _summary(row["old"]),
        "new": _summary(row["new"]),
        "test": {"path": test["path"], "name": test["name"], "source": test.get("source", "")},
        "reproduce": {
            side: {"revision": revisions.get(side, ""), "command": _command(test)}
            for side in ("old", "new")
        },
    }
    if tier is not None:
        item["group"] = DIFFERS
        item["strength"], item["note"] = _TIERS[tier]
        item["rank"] = tier
    elif _status(row["old"]) in ("failed", "不存在"):
        item["group"] = CONFIRMED
    else:
        item["group"] = UNCHANGED
    return item


def _priority(item: dict) -> int:
    """A broken previously-working input first, then the head-on check of a claim, then variants."""
    if item["rank"] == 0:
        return 0
    return 1 if item["_kind"] == "core" else 2


def _spread(items: list[dict]) -> list[dict]:
    """Strongest first, then rotate across explanation sentences so one claim cannot fill the top."""
    ordered = sorted(items, key=lambda i: (_priority(i), i["rank"], i["_order"]))
    queues: dict[str, list[dict]] = {}
    for item in ordered:
        queues.setdefault(item["claim"], []).append(item)
    result = []
    while any(queues.values()):
        best = min(_priority(q[0]) for q in queues.values() if q)
        for claim in list(queues):
            queue = queues[claim]
            if queue and _priority(queue[0]) == best:
                result.append(queue.pop(0))
    return result


def build(result: dict, top: int = 3) -> dict:
    """Build the checklist from a test-engine review result."""
    revisions = {
        side: result[side] if isinstance(result.get(side), str) else ""
        for side in ("old", "new")
    }
    rows = result.get("diagnostics", {}).get("tests", [])
    differs, confirmed, unchanged = [], [], []
    skipped = 0
    for order, row in enumerate(rows):
        if not isinstance(row, dict) or not _usable(row):
            skipped += 1
            continue
        item = _item(row, revisions)
        item["_order"], item["_kind"] = order, row["hypothesis"].get("kind", "")
        {DIFFERS: differs, CONFIRMED: confirmed, UNCHANGED: unchanged}[item["group"]].append(item)
    differs = _spread(differs)
    for item in differs + confirmed + unchanged:
        item.pop("_order")
        item.pop("_kind")
        item.pop("rank", None)
    return {
        "status": result.get("status", ""),
        "revisions": revisions,
        "counts": {
            DIFFERS: len(differs),
            CONFIRMED: len(confirmed),
            UNCHANGED: len(unchanged),
            "未采用": skipped,
        },
        "top": differs[:top],
        "more": differs[top:],
        "regression_tests": [
            {"id": i["id"], "claim": i["claim"], **i["test"]} for i in confirmed
        ],
    }


def render(checklist: dict) -> str:
    """Markdown for a person: the top items in full, everything else as counts."""
    counts = checklist["counts"]
    lines = ["# 核对清单", ""]
    if not checklist["top"]:
        lines.append("没有发现与说明不符的场景。")
    else:
        lines.append(
            f"下面 {len(checklist['top'])} 个场景里，新版的行为和说明里的某句话对不上。"
            "请逐条判断是否需要处理；这不是错误判定。"
        )
    for number, item in enumerate(checklist["top"], 1):
        lines += [
            "",
            f"## {number}. {item['strength']}",
            "",
            f"- 说明原句：{item['claim']}",
            f"- 场景：{item['scenario']}",
            f"- 说明意味着：{item['expected']}",
            f"- 旧版：{item['old']}",
            f"- 新版：{item['new']}",
            f"- 复现：`{item['reproduce']['new']['command']}`（测试文件 `{item['test']['path']}`）",
        ]
    lines += [
        "",
        "---",
        "",
        f"共执行 {sum(counts.values())} 条测试："
        f"与说法不符 {counts[DIFFERS]} 条（上面列出前 {len(checklist['top'])} 条），"
        f"按说法生效 {counts[CONFIRMED]} 条，两版都符合 {counts[UNCHANGED]} 条，"
        f"不能作为证据 {counts['未采用']} 条。",
    ]
    if checklist["regression_tests"]:
        lines.append(
            f"按说法生效的 {len(checklist['regression_tests'])} 条测试可以留作回归测试，"
            "见 JSON 输出的 regression_tests。"
        )
    return "\n".join(lines) + "\n"


def write_tests(checklist: dict, directory: Path, include_regression: bool = False) -> list[Path]:
    """Save the listed tests so the reproduce commands can be run from a checkout."""
    entries = [i["test"] for i in checklist["top"] + checklist["more"]]
    if include_regression:
        entries += checklist["regression_tests"]
    written = []
    for entry in entries:
        path = directory / entry["path"]
        if path in written or not entry.get("source"):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(entry["source"], encoding="utf-8")
        written.append(path)
    return written


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
