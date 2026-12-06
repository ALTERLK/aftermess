"""Run each trusted probe twice per revision after verifying its prediction lock.

Timeout takes precedence over instability. A change in stdout, exception type
or success/failure is changed. The same exception on both sides is error.
Each script name identifies one input. Worktrees are not a security sandbox.
"""

import argparse
import json
from pathlib import Path

import yaml
from _common import WORKTREES, cli, now, repository, resolve_commit, write_json
from lock_predictions import check_lock

from aftermess.runner import outcome, run_pair


def baseline(results):
    def show(run):
        kind, value = outcome(run)
        return value if kind == "error" else json.dumps(value, ensure_ascii=False)

    return "".join(
        f"{name} → {show(data['old'][0])} → {show(data['new'][0])}\n"
        for name, data in results.items()
        if data["observed"] == "changed"
    )


def run(case, python=None):
    lock, scripts = check_lock(case)
    started = now()
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = repository(meta["repo"])
    commit = resolve_commit(repo, meta["commit"])
    parent = resolve_commit(repo, commit + "^1")
    if parent != meta["parent"]:
        raise ValueError("meta.yaml 中的父提交与 Git 记录不一致")
    pairs = run_pair(repo, parent, commit, scripts, python=python, worktrees_dir=WORKTREES)
    results = {
        pair.name: {
            "old": pair.old,
            "new": pair.new,
            "stable": pair.stable,
            "observed": pair.observed,
            "message_differs": pair.message_differs,
        }
        for pair in pairs
    }

    if check_lock(case) != (lock, scripts):
        raise ValueError("运行期间预测锁或探测列表发生变化")
    write_json(
        case / "actual.json",
        {
            "locked_at": lock["locked_at"],
            "sha256": lock["sha256"],
            "run_at": started,
            "parent": parent,
            "commit": commit,
            "python_executable": pairs[0].python_executable,
            "python_version": pairs[0].python_version,
            "probes": results,
        },
    )
    (case / "baseline.txt").write_bytes(baseline(results).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument(
        "--python",
        metavar="EXECUTABLE",
        help="Python for both revisions (default: target .venv, venv, then this interpreter)",
    )
    args = parser.parse_args()
    case = args.case.resolve()
    run(case, args.python)
    print(case / "actual.json")
    print(case / "baseline.txt")


if __name__ == "__main__":
    cli(main)
