"""Run each trusted probe twice per revision after verifying its prediction lock.

Timeout takes precedence over instability. A change in stdout, exception type
or success/failure is changed. The same exception on both sides is error.
Each script name identifies one input. Worktrees are not a security sandbox.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from _common import WORKTREES, cli, git, now, repository, resolve_commit, write_json
from lock_predictions import check_lock

TIMEOUT = 10

# Preserve the actual exception class even for multiline messages and chained errors.
LAUNCHER = """
import json, runpy, sys
from pathlib import Path
script, error_file = sys.argv[1:]
sys.argv = [script]
try:
    runpy.run_path(script, run_name="__main__")
except BaseException as exc:
    if not isinstance(exc, SystemExit) or exc.code not in (None, 0):
        Path(error_file).write_text(json.dumps([type(exc).__name__, str(exc)]), encoding="utf-8")
    raise
"""


def stop_process(proc):
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def run_once(script, tree):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PYTHONPATH=str(tree), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    with TemporaryDirectory(dir=tree.parent) as folder:
        temp = Path(folder)
        cwd = temp / "cwd"
        cwd.mkdir()
        env.update(TMPDIR=folder, TEMP=folder, TMP=folder)
        error_file = temp / "error.json"
        output = temp / "stdout"
        timed_out = False
        with (
            output.open("wb") as stream,
            subprocess.Popen(
                [sys.executable, "-B", "-P", "-u", "-c", LAUNCHER, script, error_file],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            ) as proc,
        ):
            try:
                proc.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_process(proc)
            except BaseException:
                stop_process(proc)
                raise
        exception = message = None
        if not timed_out and error_file.is_file():
            exception, message = json.loads(error_file.read_bytes())
        return {
            "stdout": output.read_bytes().decode("utf-8", "replace"),
            "exception": exception,
            "message": message,
            "exit_code": proc.returncode,
            "timeout": timed_out,
        }


def repeat(script, repo, tree, sha):
    runs = []
    for _ in range(2):
        # A probe may write next to a module even with an isolated working directory.
        state = git(
            tree, "status", "--porcelain=v2", "--branch", "--ignored", "--untracked-files=all"
        )
        if state.splitlines() != [f"# branch.oid {sha}".encode(), b"# branch.head (detached)"]:
            git(repo, "worktree", "remove", "--force", str(tree))
            git(repo, "worktree", "add", "--detach", str(tree), sha)
        runs.append(run_once(script, tree))
    return runs


def outcome(run):
    if run["timeout"]:
        return ("timeout", None)
    if run["exception"]:
        return ("error", run["exception"])
    if run["exit_code"]:
        return ("error", f"exit {run['exit_code']}")
    return ("stdout", run["stdout"])


def summarize(old, new):
    left, right = outcome(old[0]), outcome(new[0])
    stable = left == outcome(old[1]) and right == outcome(new[1])
    if any(r["timeout"] for r in old + new):
        observed = "timeout"
    elif not stable:
        observed = "unstable"
    elif left != right:
        observed = "changed"
    elif left[0] == "error":
        observed = "error"
    else:
        observed = "unchanged"
    messages = {r["message"] for r in old + new if r["exception"]}
    return {
        "old": old,
        "new": new,
        "stable": stable,
        "observed": observed,
        "message_differs": len(messages) > 1,
    }


def baseline(results):
    def show(run):
        kind, value = outcome(run)
        return value if kind == "error" else json.dumps(value, ensure_ascii=False)

    return "".join(
        f"{name} → {show(data['old'][0])} → {show(data['new'][0])}\n"
        for name, data in results.items()
        if data["observed"] == "changed"
    )


def run(case):
    lock, scripts = check_lock(case)
    started = now()
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = repository(meta["repo"])
    commit = resolve_commit(repo, meta["commit"])
    parent = resolve_commit(repo, commit + "^1")
    if parent != meta["parent"]:
        raise ValueError("meta.yaml 中的父提交与 Git 记录不一致")
    WORKTREES.mkdir(exist_ok=True)
    results = {}
    with TemporaryDirectory(dir=WORKTREES) as folder, ExitStack() as stack:
        old, new = Path(folder) / "old", Path(folder) / "new"
        for tree, sha in ((old, parent), (new, commit)):
            git(repo, "worktree", "add", "--detach", str(tree), sha)
            stack.callback(git, repo, "worktree", "remove", "--force", str(tree))
        for script in scripts:
            before = repeat(script, repo, old, parent)
            after = repeat(script, repo, new, commit)
            results[script.name] = summarize(before, after)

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
            "probes": results,
        },
    )
    (case / "baseline.txt").write_bytes(baseline(results).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    case = parser.parse_args().case.resolve()
    run(case)
    print(case / "actual.json")
    print(case / "baseline.txt")


if __name__ == "__main__":
    cli(main)
