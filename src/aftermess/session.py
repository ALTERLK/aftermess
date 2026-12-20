"""A local review session that a coding agent drives from its own shell.

The agent that hosts the session writes the tests. Aftermess prepares clean checkouts of
both revisions, runs each submitted test in both of them with the offline runner, and
turns the observations into a checklist. No model is called from here.

    aftermess session start --old BASE --new HEAD --explanation EXPLANATION.md
    aftermess session exercise --quote "..." --file pkg/mod.py --input "..." --expected "..." --source test.py
    aftermess session finish
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
import tokenize
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

from . import budget, checklist, context, runner
from ._git import repository
from .verification import engine, planning, source
from .verification.execution import Checkout, PreflightFailure

STATE = "aftermess-session.json"
DEFAULT_MINUTES = 15


class Rejected(Exception):
    """The submitted file was not a usable test; the agent corrects it with another call."""


class _OneFile:
    def __init__(self, answer):
        self.answer = answer

    def ask(self, phase, data):
        if phase != "write" or "feedback" in data:
            raise Rejected
        return self.answer


def _git_dir(repo: Path) -> Path:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    return Path(out)


def state_path(repo: Path) -> Path:
    return _git_dir(repo) / STATE


class Review:
    """Everything that must stay alive between agent calls: checkouts, revisions, rows."""

    def __init__(self, repo, old, new, explanation, problem=None, minutes=DEFAULT_MINUTES, python=None):
        self.repo = repository(Path(repo))
        self.explanation = explanation
        self.problem = problem
        self.deadline = time.monotonic() + minutes * 60
        self.stack = ExitStack()
        self.ctx = context.collect(self.repo, old, new)
        self.rows: list[dict] = []
        self.plans: dict[str, dict] = {}
        self.python = python

    def start(self) -> dict:
        limits = runner.DEFAULT_IMPORT_LIMITS
        trees, defaults = self.stack.enter_context(
            runner._checkouts(self.repo, (self.ctx.old, self.ctx.new), None)
        )
        executable = runner.select_python(self.repo, self.python)
        self.sides = source.revisions(self.repo, self.ctx, trees)
        self.pair = [
            Checkout(self.repo, tree, executable, revision, env, self.deadline, limits.timeout)
            for tree, revision, env in zip(trees, self.sides, defaults, strict=True)
        ]
        log = {"preflight": {}}
        until = min(self.deadline, time.monotonic() + limits.budget)
        try:
            examples = engine._preflight(self.pair, log, until, limits.workers)
        except budget.Exhausted as exc:
            raise PreflightFailure("预检总预算耗尽") from exc
        self.inputs = source.material(
            self.ctx, trees, self.sides, self.explanation, self.problem, examples
        )
        self.directory = PurePosixPath(next(iter(self.inputs["tests"]), "")).parent.as_posix()
        return {
            "old": self.ctx.old,
            "new": self.ctx.new,
            "changed_files": sorted(self.sides[1].targets),
            "test_directory": self.directory,
            "existing_test_examples": examples[:5],
            "interpreter": runner.python_info(executable),
            "seconds_left": self.remaining(),
        }

    def remaining(self) -> int:
        return max(0, int(self.deadline - time.monotonic()))

    def _proposal(self, args, ident, issues):
        basic = {
            "file": args["file"],
            "input": args["input"],
            "scenario": args["input"],
            "expected": args["expected"],
        }
        claim = {"quote": args["quote"], "core": basic, "gaps": []}
        parent = args.get("core_id")
        if parent:
            core = self.plans.get(parent)
            if (
                not core
                or core["kind"] != "core"
                or core["quote"] != planning.quote_span(self.explanation, args["quote"])
            ):
                raise ValueError("core_id must name an earlier core with the same exact quote")
            gap = dict(basic, cue=args.get("cue"), dimension=args.get("dimension"))
            claim.update(core=core, gaps=[gap])
        choices = planning.hypotheses({"claims": [claim]}, self.explanation, self.sides[1].targets, issues)
        if parent and len(choices) != 2:
            raise ValueError("A gap must vary a concrete input and cite a literal cue from the quote")
        return dict(choices[-1], id=ident, claim=parent or ident)

    def exercise(self, args: dict) -> dict:
        if not budget.remaining(self.deadline):
            raise budget.Exhausted
        ident = f"p{len(self.rows) + 1:03}"
        issues: list = []
        row = {"attempts": [], "repairs": 0, "issues": issues}
        if args.get("repair_of"):
            earlier = next((r for r in self.rows if r["hypothesis"]["id"] == args["repair_of"]), None)
            if earlier is None:
                raise ValueError("repair_of names no earlier test")
            row["repair_of"] = args["repair_of"]
        hypothesis = self._proposal(args, ident, issues)
        row["hypothesis"] = hypothesis
        self.plans[ident] = hypothesis
        self.rows.append(row)
        answer = {"source": args["source"], "stubs": list(args.get("stubs") or [])}
        try:
            engine._exercise(self.ctx, self.pair, self.inputs, self.directory, row, _OneFile(answer), {})
        except Rejected:
            pass
        except (SyntaxError, ValueError, tokenize.TokenError) as exc:
            row["reason"] = str(exc)
        return describe(row, self.remaining())

    def finish(self, top: int = 3) -> dict:
        result = {
            "engine": "tests",
            "old": self.ctx.old,
            "new": self.ctx.new,
            "status": "已检查" if self.rows else "没有测试",
            "diagnostics": {"tests": self.rows},
        }
        return {"result": result, "checklist": checklist.build(result, top)}

    def close(self):
        self.stack.close()


def _brief(run: dict | None) -> dict | None:
    if not run:
        return None
    return {
        "status": run.get("status"),
        "exception": run.get("exception"),
        "message": (run.get("message") or "")[:600],
        "tail": (run.get("tail") or "")[-1200:],
    }


def describe(row: dict, seconds_left: int) -> dict:
    """What the agent needs to decide its next test or correction."""
    last = row["attempts"][-1] if row["attempts"] else {}
    data = {
        "id": row["hypothesis"]["id"],
        "kind": row["hypothesis"]["kind"],
        "reason": row.get("reason", ""),
        "new": _brief(row.get("new") or last.get("new")),
        "old": _brief(row.get("old")),
        "seconds_left": seconds_left,
    }
    if last.get("error"):
        data["error"] = last["error"]
    if row.get("reason") and "old" not in row:
        data["hint"] = "Not usable yet. Fix the test and resubmit with --repair-of " + data["id"]
    elif row.get("new", {}).get("status") == "failed":
        data["hint"] = "New revision does not match the quoted sentence in this scenario."
    return data


# ---------------------------------------------------------------- server side


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        server = self.server
        try:
            request = json.loads(self.rfile.readline())
            if request.get("token") != server.token:
                raise PermissionError("bad session token")
            name, args = request["name"], request.get("arguments", {})
            with server.lock:
                if name == "exercise":
                    body = server.review.exercise(args)
                elif name == "status":
                    body = {"tests": len(server.review.rows), "seconds_left": server.review.remaining()}
                elif name == "finish":
                    body = server.review.finish(int(args.get("top", 3)))
                    threading.Thread(target=server.shutdown, daemon=True).start()
                elif name == "stop":
                    body = {"stopped": True}
                    threading.Thread(target=server.shutdown, daemon=True).start()
                else:
                    raise ValueError("unknown request")
            reply = {"ok": True, "body": body}
        except budget.Exhausted:
            reply = {"ok": False, "error": "time budget exhausted; run finish"}
        except Exception as exc:  # reported to the agent, never fatal to the session
            reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:800]}
        self.wfile.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))


def serve(spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    state = Path(spec["state"])
    review = None
    try:
        review = Review(
            spec["repo"],
            spec["old"],
            spec["new"],
            spec["explanation"],
            spec.get("problem"),
            spec["minutes"],
            spec.get("python"),
        )
        ready = review.start()
    except (PreflightFailure, OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        state.write_text(json.dumps({"status": "无法评估", "error": str(exc)}, ensure_ascii=False), "utf-8")
        if review:
            review.close()
        return 1
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler) as server:
        server.review, server.token, server.lock = review, spec["token"], threading.Lock()
        state.write_text(
            json.dumps(
                {"status": "ready", "port": server.server_address[1], "token": spec["token"],
                 "pid": os.getpid(), "ready": ready},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            review.close()
            state.unlink(missing_ok=True)
    return 0


# ---------------------------------------------------------------- client side


def _call(repo: Path, name: str, arguments: dict | None = None, timeout: float = 900) -> dict:
    path = state_path(repo)
    if not path.exists():
        raise SystemExit("No session is running here. Start one with: aftermess session start ...")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("status") != "ready":
        raise SystemExit(f"Session unavailable: {state.get('error', state.get('status'))}")
    with socket.create_connection(("127.0.0.1", state["port"]), timeout=timeout) as conn:
        message = {"token": state["token"], "name": name, "arguments": arguments or {}}
        conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data)
    if not reply.get("ok"):
        raise SystemExit("aftermess: " + reply.get("error", "request failed"))
    return reply["body"]


WORKTREE = "WORKTREE"


def snapshot(repo: Path) -> str:
    """Commit the working tree, untracked files included, without touching HEAD or the index."""
    index = _git_dir(repo) / "aftermess-snapshot.index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}

    def git(*args, **kwargs):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              text=True, timeout=120, **kwargs).stdout.strip()

    try:
        git("read-tree", "HEAD", env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env)
    finally:
        index.unlink(missing_ok=True)
    return git("-c", "user.name=aftermess", "-c", "user.email=aftermess@localhost",
               "commit-tree", tree, "-p", "HEAD", "-m", "aftermess working tree snapshot")


def _start(args) -> int:
    repo = repository(Path(args.repo))
    path = state_path(repo)
    if path.exists():
        raise SystemExit(f"A session is already running ({path}). Run 'aftermess session stop' first.")
    if args.new == WORKTREE:
        args.new = snapshot(repo)
    explanation = Path(args.explanation).read_text(encoding="utf-8")
    problem = Path(args.problem).read_text(encoding="utf-8") if args.problem else None
    spec = path.with_suffix(".spec.json")
    spec.write_text(
        json.dumps(
            {"repo": str(repo), "old": args.old, "new": args.new, "explanation": explanation,
             "problem": problem, "minutes": args.minutes, "python": args.python,
             "token": secrets.token_hex(16), "state": str(path)},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "aftermess.session", "serve", str(spec)]
    flags = {}
    if os.name == "nt":
        flags["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        flags["start_new_session"] = True
    log = path.with_suffix(".log").open("w", encoding="utf-8")
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags)
    limit = time.monotonic() + args.wait
    while time.monotonic() < limit:
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            spec.unlink(missing_ok=True)
            if state["status"] != "ready":
                path.unlink(missing_ok=True)
                print(json.dumps(state, ensure_ascii=False, indent=2))
                return 1
            print(json.dumps(state["ready"], ensure_ascii=False, indent=2))
            return 0
        time.sleep(0.5)
    raise SystemExit("Session did not become ready in time; see " + str(path.with_suffix(".log")))


def _exercise(args) -> int:
    body = _call(
        Path(args.repo),
        "exercise",
        {
            "quote": args.quote,
            "file": args.file,
            "input": args.input,
            "expected": args.expected,
            "source": Path(args.source).read_text(encoding="utf-8"),
            "stubs": args.stub or [],
            **{k: v for k in ("core_id", "cue", "dimension", "repair_of") if (v := getattr(args, k))},
        },
    )
    print(json.dumps(body, ensure_ascii=False, indent=2))
    return 0


def _finish(args) -> int:
    repo = Path(args.repo)
    body = _call(repo, "finish", {"top": args.top})
    out = Path(args.output) if args.output else _git_dir(repo) / "aftermess"
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps(body["result"], ensure_ascii=False, indent=1), "utf-8")
    (out / "checklist.json").write_text(
        json.dumps(body["checklist"], ensure_ascii=False, indent=1), "utf-8"
    )
    tests = Path(args.write_tests) if args.write_tests else out / "tests"
    checklist.write_tests(body["checklist"], tests, args.include_regression)
    text = checklist.render(body["checklist"])
    text += f"\n测试文件保存在 `{tests}`，复制到仓库对应位置后即可运行复现命令。\n"
    (out / "checklist.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"(saved to {out})")
    return 0


def _simple(name):
    def run(args) -> int:
        print(json.dumps(_call(Path(args.repo), name), ensure_ascii=False, indent=2))
        return 0

    return run


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="aftermess session", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--repo", default=".", help="Repository (default: current directory)")
    actions = top.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="Prepare both revisions and run the preflight")
    start.add_argument("--old", required=True, help="Revision before the change")
    start.add_argument("--new", default="HEAD",
                       help="Revision with the change (default: HEAD); WORKTREE for uncommitted edits")
    start.add_argument("--explanation", required=True, help="File with the agent's explanation")
    start.add_argument("--problem", help="Optional file with the original task description")
    start.add_argument("--minutes", type=float, default=DEFAULT_MINUTES)
    start.add_argument("--python", help="Interpreter for both revisions")
    start.add_argument("--wait", type=float, default=600, help="Seconds to wait for the preflight")
    start.set_defaults(run=_start)
    ex = actions.add_parser("exercise", help="Run one test file in both revisions")
    ex.add_argument("--quote", required=True, help="Sentence copied verbatim from the explanation")
    ex.add_argument("--file", required=True, help="Changed source file the test exercises")
    ex.add_argument("--input", required=True, help="The concrete scenario")
    ex.add_argument("--expected", required=True, help="What the quoted sentence implies")
    ex.add_argument("--source", required=True, help="Python file with one test_ function")
    ex.add_argument("--stub", action="append", help="External target replaced by the test")
    ex.add_argument("--core-id", dest="core_id")
    ex.add_argument("--cue")
    ex.add_argument("--dimension")
    ex.add_argument("--repair-of", dest="repair_of")
    ex.set_defaults(run=_exercise)
    fin = actions.add_parser("finish", help="Stop the session and print the checklist")
    fin.add_argument("--top", type=int, default=3)
    fin.add_argument("--output", help="Directory for result.json, checklist.json and checklist.md")
    fin.add_argument("--write-tests", help="Also save the listed tests under this directory")
    fin.add_argument("--include-regression", action="store_true")
    fin.set_defaults(run=_finish)
    for name in ("status", "stop"):
        actions.add_parser(name).set_defaults(run=_simple(name))
    return top


def cli(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        raise SystemExit(serve(Path(sys.argv[2])))
    raise SystemExit(cli(sys.argv[1:]))
