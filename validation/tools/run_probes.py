"""Run each trusted probe twice per revision after verifying its prediction lock.

Timeout takes precedence over instability. A change in stdout, exception type
or success/failure is changed. The same exception on both sides is error.
Each script name identifies one input. Worktrees are not a security sandbox.
"""

import argparse
import json
import os
import shutil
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


def select_python(repo, requested):
    """Keep virtual environment symlinks intact when making the path absolute."""
    if requested is not None:
        path = Path(requested).expanduser()
        if not path.is_file():
            found = shutil.which(os.path.expanduser(requested))
            if not found:
                raise ValueError(f"--python 找不到可执行文件 {requested}")
            path = Path(found)
        return path.absolute()

    relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    for name in (".venv", "venv"):
        candidate = repo / name / relative
        if candidate.is_file():
            return candidate
    return Path(sys.executable)


def python_info(executable):
    # Ask the selected interpreter, independently of the runner and its installed packages.
    result = subprocess.run(
        [
            executable,
            "-I",
            "-B",
            "-S",
            "-c",
            "import json, sys; print(json.dumps([sys.executable, sys.version.split()[0]]))",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=TIMEOUT,
    )
    if result.returncode:
        raise ValueError(
            f"无法获取 Python 版本 {executable}: {result.stderr.decode(errors='replace').strip()}"
        )
    try:
        path, version = json.loads(result.stdout)
        if tuple(map(int, version.split(".")[:2])) < (3, 11):
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"需要 Python 3.11+ 解释器 {executable}") from exc
    return {"python_executable": path, "python_version": version}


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


def run_once(script, tree, python):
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
                [python, "-B", "-P", "-u", "-c", LAUNCHER, script, error_file],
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


def repeat(script, repo, tree, sha, python):
    runs = []
    for _ in range(2):
        # A probe may write next to a module even with an isolated working directory.
        state = git(
            tree, "status", "--porcelain=v2", "--branch", "--ignored", "--untracked-files=all"
        )
        if state.splitlines() != [f"# branch.oid {sha}".encode(), b"# branch.head (detached)"]:
            git(repo, "worktree", "remove", "--force", str(tree))
            git(repo, "worktree", "add", "--detach", str(tree), sha)
        runs.append(run_once(script, tree, python))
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


def run(case, python=None):
    lock, scripts = check_lock(case)
    started = now()
    meta = yaml.safe_load((case / "meta.yaml").read_bytes())
    repo = repository(meta["repo"])
    commit = resolve_commit(repo, meta["commit"])
    parent = resolve_commit(repo, commit + "^1")
    if parent != meta["parent"]:
        raise ValueError("meta.yaml 中的父提交与 Git 记录不一致")
    python = select_python(repo, python)
    interpreter = python_info(python)
    WORKTREES.mkdir(exist_ok=True)
    results = {}
    with TemporaryDirectory(dir=WORKTREES) as folder, ExitStack() as stack:
        old, new = Path(folder) / "old", Path(folder) / "new"
        for tree, sha in ((old, parent), (new, commit)):
            git(repo, "worktree", "add", "--detach", str(tree), sha)
            stack.callback(git, repo, "worktree", "remove", "--force", str(tree))
        for script in scripts:
            before = repeat(script, repo, old, parent, python)
            after = repeat(script, repo, new, commit, python)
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
            **interpreter,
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
