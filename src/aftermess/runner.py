"""Run trusted scripts against two isolated revisions. A worktree is not a sandbox."""

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

from . import budget
from ._git import git, repository, resolve_commit
from .console import printed_failure
from .environment import placeholders, system_env
from .schema import Context, Observation, Pair

TIMEOUT = 10
UPGRADE = "# two-phase state transfer\n"
_registration = Lock()


@dataclass(frozen=True)
class ImportLimits:
    timeout: float = 60
    budget: float = 180
    workers: int = 4

    def __post_init__(self):
        if not all(math.isfinite(s) and s > 0 for s in (self.timeout, self.budget)):
            raise ValueError("导入时限和预检总预算必须是有限的正数")
        if not isinstance(self.workers, int) or not 1 <= self.workers <= 32:
            raise ValueError("预检并行数须在 1 至 32 之间")


DEFAULT_IMPORT_LIMITS = ImportLimits()

# Preserve the actual exception class even for multiline messages and chained errors.
LAUNCHER = """
import json, os, runpy, sys
from pathlib import Path
script, error_file, repo = sys.argv[1:]
sys.argv = [script]
# Editable installs can put the live checkout ahead of a revision or mask a deletion.
root = Path(os.environ["PYTHONPATH"]).resolve()
src = root / "src"
live = {Path(repo), Path(repo) / "src", root, src}
sys.path[:] = [str(root)] + [p for p in sys.path if p and Path(p).resolve() not in live]
if src.is_dir():
    sys.path.insert(1, str(src))
try:
    runpy.run_path(script, run_name="__main__")
except BaseException as exc:
    if not isinstance(exc, SystemExit) or exc.code not in (None, 0):
        Path(error_file).write_text(json.dumps([type(exc).__name__, str(exc)]), encoding="utf-8")
    raise
"""


def select_python(repo: Path, requested: str | Path | None = None) -> Path:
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


def _child_env() -> dict[str, str]:
    return system_env()


def python_info(executable: Path) -> dict[str, str]:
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
        env=_child_env(),
    )
    if result.returncode:
        raise ValueError(
            f"无法获取 Python 版本 {executable}: {result.stderr.decode(errors='replace').strip()}"
        )
    try:
        path, version = json.loads(result.stdout)
        if tuple(map(int, version.split(".")[:2])) < (3, 9):
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"需要 Python 3.9+ 解释器 {executable}") from exc
    return {"python_executable": path, "python_version": version}


def stop_process(proc: subprocess.Popen) -> None:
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


@contextmanager
def _run_directory(parent: Path | None, prefix: str | None = None):
    folder = TemporaryDirectory(dir=parent, prefix=prefix)
    try:
        # macOS hands out /var/... temp paths that resolve to /private/var/...; containment
        # checks compare resolved paths, so the directory itself is resolved once here.
        yield Path(folder.name).resolve()
    finally:
        # Windows may keep the working directory open briefly after a process tree exits.
        for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
            try:
                folder.cleanup()
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
        else:
            folder.cleanup()


def run_once(
    script: Path,
    tree: Path,
    python: Path,
    repo: Path,
    revision: str | None = None,
    defaults: dict[str, str] | None = None,
    *,
    state: Path | None = None,
    phase: str = "single",
    timeout: float | None = None,
) -> Observation:
    env = _child_env()
    for name, value in (defaults if defaults is not None else placeholders(tree)).items():
        env.setdefault(name, value)
    if revision is not None:
        env["AFTERMESS_REVISION"] = revision
    env.update(PYTHONPATH=str(tree), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    with _run_directory(tree.parent) as temp:
        folder = str(temp)
        if state is None:
            state = temp / "state"
            state.mkdir()
        env.update(
            AFTERMESS_STATE=str(state),
            AFTERMESS_PHASE=phase,
            TMPDIR=folder,
            TEMP=folder,
            TMP=folder,
            HOME=folder,
            USERPROFILE=folder,
            APPDATA=folder,
            LOCALAPPDATA=folder,
            XDG_CACHE_HOME=folder,
            XDG_CONFIG_HOME=folder,
        )
        error_file = temp / "error.json"
        version_log = temp / "versions.txt"
        git_path = shutil.which("git")
        if git_path:
            binary = Path(git_path).resolve()
            if (
                binary.name.lower() in ("git", "git.exe")
                and not binary.is_relative_to(repo)
                and not binary.is_relative_to(tree)
            ):
                env.update(AFTERMESS_GIT=str(binary), AFTERMESS_VERSION_LOG=str(version_log))
        output = temp / "stdout"
        errors = temp / "stderr"
        captured = temp / "captured"
        env["AFTERMESS_CAPTURE"] = str(captured)
        timed_out = False
        with (
            output.open("wb") as stream,
            errors.open("wb") as err,
            subprocess.Popen(
                # Isolated startup also works before 3.11. LAUNCHER adds only the
                # selected checkout after loading its own standard library modules.
                [python, "-I", "-B", "-X", "utf8", "-u", "-c", LAUNCHER, script, error_file, repo],
                cwd=tree,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=err,
                start_new_session=os.name != "nt",
            ) as proc,
        ):
            try:
                proc.wait(timeout=TIMEOUT if timeout is None else timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_process(proc)
            except BaseException:
                stop_process(proc)
                raise
        exception = message = None
        if not timed_out and error_file.is_file():
            exception, message = json.loads(error_file.read_bytes())
        result: Observation = {
            "stdout": output.read_bytes().decode("utf-8", "replace"),
            "exception": exception,
            "message": message,
            "exit_code": proc.returncode,
            "timeout": timed_out,
        }
        if not timed_out and not proc.returncode and captured.is_file():
            for key, path in (("stderr", errors), ("captured_stdout", captured)):
                if path.is_file() and not path.is_symlink():
                    text = path.read_bytes().decode("utf-8", "replace")
                    if printed_failure(text):
                        result[key] = text
        if version_log.is_file():
            result["version_queries"] = [
                ["git", flag] for flag in version_log.read_text(encoding="ascii").splitlines()
            ]
        return result


def _remove_worktree(repo, tree):
    """A Windows directory handle may outlive the process, even after Git detaches it."""
    registered = True
    error = None
    for delay in (0, 0.05, 0.1, 0.2, 0.4, 0.8, 1.6):
        if delay:
            time.sleep(delay)
        if registered:
            try:
                git(repo, "worktree", "remove", "--force", str(tree))
                return
            except ValueError as exc:
                if not any(
                    x in str(exc).lower()
                    for x in (
                        "permission denied",
                        "access is denied",
                        "used by another process",
                        "device or resource busy",
                        "sharing violation",
                    )
                ):
                    raise
                error = exc
                records = git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
                registered = any(
                    Path(os.fsdecode(row[9:])).resolve() == tree.resolve()
                    for row in records
                    if row.startswith(b"worktree ")
                )
        if not registered:
            # Git may have unregistered the tree and removed every file except the
            # checkout directory. Do not force removal of any remaining contents.
            try:
                tree.rmdir()
            except FileNotFoundError:
                return
            except PermissionError as exc:
                error = exc
            else:
                return
    raise error


def _register(repo, tree, sha):
    # Concurrent checkouts have the same basename. Let Git assign each a
    # distinct administration directory before another registration starts.
    with _registration:
        git(repo, "worktree", "add", "--detach", str(tree), sha)


def _clean(repo, tree, sha):
    state = git(tree, "status", "--porcelain=v2", "--branch", "--ignored", "--untracked-files=all")
    if state.splitlines() != [f"# branch.oid {sha}".encode(), b"# branch.head (detached)"]:
        _remove_worktree(repo, tree)
        _register(repo, tree, sha)


def _trial(script, tree, python, repo, sha, env, schedule, side, **options):
    # Cleaning or restoring state can also consume the case budget. Never shorten
    # a single trial to fit: a budget cutoff is not evidence of a program timeout.
    _clean(repo, tree, sha)
    if schedule is not None:
        window = schedule.windows[script.name]
        timeout = (window.old, window.new)[side]
        if budget.remaining(schedule.deadline) < timeout:
            raise budget.Exhausted
        options["timeout"] = timeout
    return run_once(script, tree, python, repo, sha, env, **options)


def repeat(
    script: Path,
    repo: Path,
    tree: Path,
    sha: str,
    python: Path,
    defaults: dict[str, str] | None = None,
    *,
    schedule: budget.Schedule | None = None,
    side: int = 0,
) -> list[Observation]:
    return [_trial(script, tree, python, repo, sha, defaults, schedule, side) for _ in range(2)]


def _upgrade(script, repo, trees, revisions, python, envs, schedule=None):
    """Run a fresh old writer per trial. Use its original directory for the new reader."""
    before, after = [], []
    for _ in range(2):
        with _run_directory(trees[0].parent) as folder:
            shared = folder / "shared"
            shared.mkdir()
            seed = _trial(
                script,
                trees[0],
                python,
                repo,
                revisions[0],
                envs[0],
                schedule,
                0,
                state=shared,
                phase="write",
            )
            if seed["timeout"] or seed["exit_code"]:
                failed = {
                    **seed,
                    "exception": "StateSetupError",
                    "message": str((seed["exception"], seed["message"])),
                }
                before.append(failed)
                after.append(dict(failed))
                continue
            control = folder / "snapshot"
            if shared.is_symlink() or shared.resolve().parent != folder.resolve():
                raise ValueError("Invalid state root")
            for file in shared.rglob("*"):
                if file.is_symlink() or not file.resolve().is_relative_to(shared):
                    raise ValueError("Links are not allowed in transferred state")
            shutil.copytree(shared, control)
            for i, out in enumerate((before, after)):
                if i:
                    # Restore the snapshot at the same path, including any absolute file keys.
                    if shared.exists():
                        if shared.is_symlink() or shared.resolve().parent != folder.resolve():
                            raise ValueError("Invalid state root")
                        shared.rename(folder / "after-control")
                    control.rename(shared)
                result = _trial(
                    script,
                    trees[i],
                    python,
                    repo,
                    revisions[i],
                    envs[i],
                    schedule,
                    i,
                    state=shared,
                    phase="read",
                )
                if queries := seed.get("version_queries"):
                    result["version_queries"] = [*queries, *result.get("version_queries", [])]
                out.append(result)
    return before, after


def outcome(run: Observation) -> tuple[str, str | None]:
    if run["timeout"]:
        return ("timeout", None)
    if run["exception"]:
        return ("error", run["exception"])
    if run["exit_code"]:
        return ("error", f"exit {run['exit_code']}")
    return ("stdout", run["stdout"])


def summarize(old: list[Observation], new: list[Observation]) -> dict:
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


def harness(modules: Iterable[str]) -> str:
    """Use the same self-contained import and offline guard in both stages."""
    return "\n".join(
        files("aftermess").joinpath(m + ".py").read_text(encoding="utf-8") for m in modules
    )


@contextmanager
def _checkout(repo, sha, worktrees_dir, prefix):
    if worktrees_dir is not None:
        worktrees_dir = Path(worktrees_dir).resolve()
        worktrees_dir.mkdir(parents=True, exist_ok=True)
    with _run_directory(worktrees_dir, prefix=prefix) as folder:
        tree = folder / repo.name
        _register(repo, tree, sha)
        try:
            yield tree
        finally:
            _remove_worktree(repo, tree)


@contextmanager
def _checkouts(repo, revisions, worktrees_dir):
    with ExitStack() as stack:
        trees = [
            stack.enter_context(_checkout(repo, sha, worktrees_dir, side + "-"))
            for side, sha in zip(("old", "new"), revisions, strict=True)
        ]
        yield trees, [placeholders(tree) for tree in trees]


def _import_result(side, file, name, run):
    row = {"side": side, "file": file, "module": name, "ok": False}
    if queries := run.get("version_queries"):
        row["version_queries"] = queries
    if run["timeout"]:
        row["reason"] = "导入超时"
    elif run["exception"]:
        row["reason"] = f"{run['exception']}: {run['message']}"
    elif run["exit_code"] or run["stdout"].strip() != json.dumps([name, file]):
        row["reason"] = f"未确认模块来源（退出码 {run['exit_code']}）"
    else:
        row.update(ok=True, origin=file)
    return row


def _import_group(repo, executable, parent, code, start, limits, group):
    """Give each concurrent worker a private checkout. Reuse it only while clean."""
    sha, jobs = group
    deadline = start + limits.budget
    results = {}
    with ExitStack() as stack:
        tree = None
        for name, file in jobs:
            if monotonic() < deadline:
                if tree is None:
                    tree = stack.enter_context(_checkout(repo, sha, parent, "import-"))
                    env = placeholders(tree)
                else:
                    _clean(repo, tree, sha)
                script = tree.parent / "import_check.py"
                script.write_bytes(
                    (code + f"\n_check_import({name!r}, {file!r}, _offline)\n").encode()
                )
            began = monotonic()
            remaining = deadline - began
            if remaining <= 0:
                result = {"timeout": True}
            else:
                result = run_once(
                    script, tree, executable, repo, sha, env, timeout=min(limits.timeout, remaining)
                )
            ended = monotonic()
            # Include interpreter startup, but never charge queue or checkout time.
            timing = {"elapsed_seconds": round(ended - began, 3)}
            if result["timeout"] or ended > deadline:
                result["timeout"] = True
                timing.update(
                    timeout_kind="budget" if remaining <= limits.timeout else "module",
                    preflight_seconds=round(ended - start, 3),
                )
            results[sha, name] = result, timing
    return results


def preflight(
    repo: Path,
    ctx: Context,
    *,
    python: str | Path | None = None,
    worktrees_dir: Path | None = None,
    limits: ImportLimits = DEFAULT_IMPORT_LIMITS,
    timings: dict[tuple[str, str], float] | None = None,
) -> list[dict]:
    """Import each target and linked entry once per existing revision in a fresh process."""
    start = monotonic()
    targets = {d.file for t in ctx.targets for d in (t.old, t.new) if d}
    targets.update(e.file for e in ctx.entries)
    targets.update(d.file for e in ctx.entries for d in (e.old, e.new) if d)
    repo = repository(repo)
    executable = select_python(repo, python)
    python_info(executable)
    code = harness(("_probe", "_external"))
    requests = []
    jobs = {}
    for side, sha in (("old", ctx.old), ("new", ctx.new)):
        for file in sorted(targets & ctx.modules[sha].keys()):
            name = ctx.module(sha, file).name
            requests.append((side, sha, name, file))
            jobs.setdefault(sha, {}).setdefault(name, file)
    if not requests:
        return []
    size = math.ceil(sum(map(len, jobs.values())) / limits.workers)
    groups = []
    for sha, modules in jobs.items():
        items = list(modules.items())
        groups.extend((sha, items[i : i + size]) for i in range(0, len(items), size))
    results = {}
    with ThreadPoolExecutor(max_workers=limits.workers) as pool:
        work = [
            pool.submit(_import_group, repo, executable, worktrees_dir, code, start, limits, group)
            for group in groups
        ]
        for worker in work:
            results.update(worker.result())
    rows = []
    for side, sha, name, file in requests:
        run, timing = results[sha, name]
        row = _import_result(side, file, name, run)
        if row["ok"] and timings is not None:
            timings[sha, file] = timing["elapsed_seconds"]
        # Keep volatile startup measurements out of replayable evidence.
        if run["timeout"]:
            row.update(timing)
        rows.append(row)
    return rows


def run_pair(
    repo: Path,
    old: str,
    new: str,
    probes: Iterable[Path],
    *,
    python: str | Path | None = None,
    worktrees_dir: Path | None = None,
    schedule: budget.Schedule | None = None,
) -> list[Pair]:
    """Run each script twice at each revision, with no ancestry or case-file requirement.

    Preserve all observations, including timeouts and unstable runs, for diagnostics.
    Each input is a path to a trusted, already rendered script. With a schedule,
    return completed pairs in input order and record omissions in schedule.skipped.
    """
    scripts = [Path(p).resolve(strict=True) for p in probes]
    if any(not p.is_file() for p in scripts):
        raise ValueError("Each probe must be a file")
    if len({p.name for p in scripts}) != len(scripts):
        raise ValueError("Probe filenames must be unique")
    order = scripts
    if schedule is not None:
        order = sorted(scripts, key=lambda p: schedule.windows[p.name].priority)
        if not any(
            budget.remaining(schedule.deadline) >= schedule.windows[p.name].required(False)
            for p in scripts
        ):
            schedule.skipped.update(p.name for p in scripts)
            return []
    repo = repository(repo)
    revisions = (resolve_commit(repo, old), resolve_commit(repo, new))
    executable = select_python(repo, python)
    interpreter = python_info(executable)
    if not scripts:
        return []
    results = {}
    with _checkouts(repo, revisions, worktrees_dir) as (trees, envs):
        for script in order:
            with script.open("rb") as stream:
                upgrade = stream.readline(64).rstrip() == UPGRADE.rstrip().encode()
            if schedule is not None and not schedule.admit(script.name, upgrade):
                continue
            try:
                if upgrade:
                    before, after = _upgrade(
                        script, repo, trees, revisions, executable, envs, schedule
                    )
                else:
                    before, after = (
                        repeat(
                            script,
                            repo,
                            trees[i],
                            revisions[i],
                            executable,
                            envs[i],
                            schedule=schedule,
                            side=i,
                        )
                        for i in range(2)
                    )
            except budget.Exhausted:
                if schedule is None:
                    raise
                schedule.skipped.add(script.name)
                continue
            results[script.name] = Pair(name=script.name, **interpreter, **summarize(before, after))
    return [results[p.name] for p in scripts if p.name in results]
