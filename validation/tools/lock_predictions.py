"""Record a timestamp and SHA-256 digest of a complete prediction sheet."""

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path

import yaml
from _common import cli, now, write_json


def prediction_sheet(case):
    path = case / "predictions.yaml"
    raw = path.read_bytes() if path.is_file() else b""
    rows = yaml.safe_load(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("先写预测")
    probes = {p.name: p for p in sorted((case / "probes").glob("*.py")) if p.is_file()}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("probe"), str):
            raise ValueError("先写预测")
        name = row["probe"]
        if not name.endswith(".py"):
            name += ".py"
        if (
            name in seen
            or name not in probes
            or row.get("expected") not in ("changed", "unchanged", "error")
            or type(row.get("confidence")) is not int
            or not 1 <= row["confidence"] <= 3
        ):
            raise ValueError("先写预测，每个脚本需有一项有效的 expected 和 confidence")
        seen.add(name)
    if seen != probes.keys():
        raise ValueError("先写预测，缺少 " + ", ".join(sorted(probes.keys() - seen)))
    return hashlib.sha256(raw).hexdigest(), list(probes.values())


def check_lock(case):
    digest, probes = prediction_sheet(case)
    path = case / "predictions.lock"
    if not path.is_file():
        raise ValueError("缺少 predictions.lock，请先运行 lock_predictions.py")
    lock = json.loads(path.read_bytes())
    if not isinstance(lock, dict) or lock.get("sha256") != digest:
        raise ValueError("predictions.lock 哈希不匹配")
    timestamp = lock.get("locked_at")
    if not isinstance(timestamp, str) or not datetime.fromisoformat(timestamp).tzinfo:
        raise ValueError("predictions.lock 时间无效")
    return lock, probes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    case = parser.parse_args().case
    digest, _ = prediction_sheet(case)
    path = case / "predictions.lock"
    if (case / "actual.json").exists():
        check_lock(case)  # Preserve the original timestamp once results are visible.
    else:
        write_json(path, {"sha256": digest, "locked_at": now()})
    print(path)


if __name__ == "__main__":
    cli(main)
