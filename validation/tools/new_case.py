"""Prepare a private case from a commit and its first parent."""

import argparse
from pathlib import Path

import yaml
from _common import VALIDATION, cli, git, repository, resolve_commit

PREDICTIONS = """\
- probe:       # probes/ 下的脚本文件名，每项对应一个脚本
  expected:    # changed / unchanged / error
  confidence:  # 1 / 2 / 3
  note:
"""

VERDICT = """\
mismatches:
  - probe:
    kind:                     # side_effect / not_fixed
    deterministic:            # yes / no
    i_knew_before:            # yes / no
    would_act:                # yes / no
    predict_right_with_diff:  # yes / no
    note:
card_valid:                   # yes / no
baseline_shows_it:            # yes / no / partly
baseline_diff_count:          # 数字
"""


def new_case(repo, ref, name):
    if not name.strip() or name in (".", "..") or any(ch in name for ch in "/\\:"):
        raise ValueError("案例名只能是单个目录名")
    case = VALIDATION / "cases" / name
    if case.exists():
        raise ValueError(f"案例已存在，拒绝覆盖 {case}")
    sha = resolve_commit(repo, ref)
    parents = git(repo, "log", "-1", "--format=%P", sha, "--").split()
    if not parents:
        raise ValueError("提交没有父提交")
    parent = parents[0].decode("ascii")
    message = git(repo, "log", "-1", "--format=format:%B", sha, "--")
    revisions = f"{parent}..{sha}"
    paths = git(repo, "diff", "--name-only", "-z", "--find-renames", revisions, "--")
    files = [name.decode("utf-8", "replace") for name in paths.split(b"\0") if name]
    diff = git(repo, "diff", "--no-ext-diff", "--no-textconv", revisions, "--")
    meta = {"repo": str(repo), "commit": sha, "parent": parent, "files": files}
    case.mkdir(parents=True)
    (case / "probes").mkdir()
    (case / "meta.yaml").write_text(
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (case / "explanation.md").write_bytes(message)
    (case / "diff.patch").write_bytes(diff)
    (case / "predictions.yaml").write_bytes(PREDICTIONS.encode())
    (case / "verdict.yaml").write_bytes(VERDICT.encode())
    return case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("commit")
    parser.add_argument("name")
    args = parser.parse_args()
    print(new_case(repository(args.repo), args.commit, args.name))
    print("预测和判定留空。这一步由 Everett 来写。")


if __name__ == "__main__":
    cli(main)
