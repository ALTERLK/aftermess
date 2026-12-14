"""Rebuild case tables from the private execution and selection cache, without running probes."""

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

# Import this checkout even when the command was run outside the repository.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aftermess.pipeline import Diagnostics

# Only early exits lack a completed comparison. Older runs did not emit case states.
STOPS = {
    "import": "无法评估",
    "no_function": "超出范围",
    "new_only": "超出范围",
    "no_repair": "超出范围",
    "incomplete": "未覆盖",
    "cache": "未覆盖",
    "partial_import": "未覆盖",
    "interrupted": "未执行",
}


def _unique(items):
    if not isinstance(items, list) or any(not isinstance(x, str) or not x for x in items):
        raise ValueError("Expected a list of nonempty identifiers")
    if len(set(items)) != len(items):
        raise ValueError("Duplicate identifier")
    return set(items)


def _status(stop, cards, compared, excluded):
    if stop is not None:
        return STOPS[stop]
    if compared:
        return "有卡" if cards else "已检查无卡"
    # Apply the same common-environment-error test used at the end of a review.
    log = Diagnostics()
    for reason in excluded.values():
        if reason.startswith("无法评估："):
            log.unevaluable.append({"reason": reason})
        elif reason == "不稳定":
            log.unstable.append({"reason": reason})
        else:
            log.unavailable.append({"reason": reason})
    log.finish([], 0)
    return log.status


def summarize(row):
    ids = _unique(row["executed"])
    excluded = row["excluded"]
    candidates = row["candidates"]
    if not isinstance(excluded, dict) or not isinstance(candidates, dict):
        raise ValueError("Expected per-probe diagnostics")
    if row.get("stop") is not None and ids:
        raise ValueError("Early exit with completed probes")
    if not excluded.keys() <= ids or not candidates.keys() <= ids - excluded.keys():
        raise ValueError("Unknown probe or excluded candidate")
    if any(not isinstance(x, str) or not x for x in excluded.values()):
        raise ValueError("Missing exclusion reason")
    if not set(candidates.values()) <= {
        "出卡",
        "同源",
        "合并或排序未入选",
        "低于出卡门槛",
        "证据不足",
    }:
        raise ValueError("Unknown selection event")
    cards = {key for key, choice in candidates.items() if choice == "出卡"}
    comparable = len(ids) - len(excluded)
    status = _status(row.get("stop"), cards, comparable, excluded)
    counts = Counter(executed=len(ids), compared=comparable, issued=len(cards))
    if "references" in row or "links" in row:
        refs = _unique(row["references"])
        links = row["links"]
        if (
            not isinstance(links, dict)
            or not links.keys() <= refs
            or not set(links.values()) <= cards
        ):
            raise ValueError("Invalid reference link")
        if len(links) != len(set(links.values())):
            raise ValueError("One card was linked to multiple references")
        counts.update(hits=len(links), references=len(refs))
    return status, counts


def _line(name, status, counts):
    recall = f"{counts['hits']}/{counts['references']}" if counts["references"] else "—"
    return (
        f"| {name} | {status} | {counts['executed']} | {counts['compared']} | "
        f"{counts['issued']} | {recall} |"
    )


def _table(group, rows):
    title, rev = group["title"], group["revision"]
    if not re.fullmatch(r"[0-9a-f]{40}", rev) or not title or "\n" in title:
        raise ValueError("Invalid cache heading")
    if not isinstance(rows, list) or not rows or len(rows) != group["count"]:
        raise ValueError("Incomplete group")
    _unique([row["id"] for row in rows])
    note = "（按旧记录推算状态）" if group["historical"] else ""
    lines = [
        f"## {title} · {rev[:7]}{note}",
        "",
        "| 案例 | 状态 | 执行 | 可比较 | 卡片 | 回归强问题召回 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    totals = Counter()
    states = Counter()
    for row in rows:
        name = row["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("Invalid case identifier")
        status, counts = summarize(row)
        lines.append(_line(name, status, counts))
        totals.update(counts)
        states[status] += 1
    lines.append(_line("合计", f"{len(rows)} 例", totals))
    lines += ["", "，".join(f"{status} {n} 例" for status, n in states.items())]
    return "\n".join(lines)


def replay(repo):
    cache = repo.resolve(strict=True) / ".local" / "replay"
    index = json.loads((cache / "index.json").read_bytes())
    if index["version"] != 1 or not index["groups"]:
        raise ValueError("Unsupported or empty replay index")
    _unique([g["file"] for g in index["groups"]])
    tables = []
    for group in index["groups"]:
        name = group["file"]
        if not re.fullmatch(r"[a-z0-9_-]+\.json", name):
            raise ValueError("Invalid cache filename")
        path = cache / name
        if path.is_symlink():
            raise ValueError("Refusing a linked cache file")
        data = path.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != group["sha256"]:
            raise ValueError(f"Checksum mismatch for {name}")
        tables.append(_table(group, json.loads(data)))
    return "\n\n".join(
        [
            "# 离线评测状态",
            "按探测编号计数。卡片数来自当时的出卡记录，不表示有效卡数。回归召回按已核对的强问题匹配关系重算。",
            *tables,
        ]
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path, help="Root of the private evaluation checkout")
    try:
        print(replay(parser.parse_args().repository))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        print(f"无法重算，请检查评测仓库和缓存完整性。{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
