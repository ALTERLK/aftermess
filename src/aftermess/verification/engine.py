"""Exercise scoped repairs with executable examples in both revisions."""

import re
import subprocess
import tokenize
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from time import monotonic

from .. import budget, cards, context, model, runner
from .._git import repository
from ..pipeline import Diagnostics
from . import decision, planning, source
from .execution import Checkout, PreflightFailure
from .requests import Limit, Requests


@contextmanager
def _stage(timings, name):
    start = monotonic()
    try:
        yield
    finally:
        timings[name] = timings.get(name, 0) + monotonic() - start


def _summary(run):
    data = {
        key: run.get(key)
        for key in ("status", "exception", "message", "tail", "blocks", "absent_target")
    }
    for key in ("message", "tail"):
        if data[key]:
            data[key] = re.sub(
                r"(?i)(?:[a-z]:[\\/]|/(?:home|users|tmp|var|private)/)[^\r\n\"']*?[\\/]([^\\/\s\"']+\.py)\b",
                r"<path>/\1",
                data[key],
            )
    return data


def _target(ctx, path, run, changed):
    """Prefer the innermost affected definition; module-level changes have no function."""
    locations = [
        (f["file"], f["line"]) for f in reversed(run.get("frames", [])) if f["file"] in changed
    ]
    locations += [(file, start) for file, start, _ in reversed(run["blocks"]) if file == path]
    for file, line in locations:
        for t in ctx.targets:
            d = t.new
            if d and d.file == file and d.line <= line < d.line + len(d.source.splitlines()):
                return file + ":" + t.function
    return path


def _exercise(ctx, pair, inputs, directory, row, requests, timings):
    h = row["hypothesis"]
    path = h["file"]
    prompt = {**inputs, "hypothesis": h, "directory": directory}
    old, new = pair
    for attempt in range(4):
        row["repairs"] = attempt
        with _stage(timings, "write"):
            answer = requests.ask("write", prompt)
            try:
                test = planning.parse_test(
                    answer, h, directory, old.revision.protected | new.revision.protected
                )
            except (SyntaxError, ValueError, tokenize.TokenError) as exc:
                feedback = {"source": answer.get("source"), "error": str(exc)}
                row["attempts"].append(feedback)
                prompt["feedback"] = feedback
                row["reason"] = "测试自身问题"
                continue
        row["test"] = asdict(test)

        def execute(checkout, test=test):
            with _stage(timings, "execute"):
                return checkout.invoke(
                    [test.node], generated=test.path, source=test.source, stubs=test.stubs
                )

        result = execute(new)
        row["attempts"].append({"source": test.source, "new": result})
        if decision.offline_blocked(result):
            break
        if planning.failed_precondition(test, result):
            row["reason"] = "测试自身问题"
            row["attempts"][-1]["error"] = "前置断言失败，尚未执行承诺行为"
        elif result["status"] not in ("passed", "failed"):
            row["reason"] = "测试超时" if result["timeout"] else "测试自身问题"
        elif not decision.reached(result, path):
            row["reason"] = "没有执行到改动"
        else:
            break
        prompt["feedback"] = {
            "source": test.source,
            "error": row["attempts"][-1].get("error", row["reason"]),
            "result": _summary(result),
        }
    else:
        return
    row.update(
        new=result, target=_target(ctx, path, result, new.revision.targets), repeats=[], stable=True
    )
    row["old"] = execute(old)
    if decision.intercepted(row):
        row.update(stable=None, reason=decision.BLOCKED)
        return
    decision.mark_absence(row["old"], result, path, old.revision, new.revision, test)
    frames = result.get("frames") or [{}]
    row["assertion"] = (
        result.get("exception") == "AssertionError"
        and frames[-1].get("file") == test.path
        and frames[-1].get("line") in test.assertions
    )
    if result["status"] == "failed":
        for _ in range(2):
            row["repeats"].append(execute(new))
            if decision.offline_blocked(row["repeats"][-1]):
                row.update(stable=None, reason=decision.BLOCKED)
                return
        trials = [result, *row["repeats"]]
        row["stable"] = bool(cards.failure_key(path, trials, "test")) and all(
            r["status"] == "failed" and decision.reached(r, path) for r in trials
        )


def _plan(requests, inputs, issues):
    # A truncated reply is never cached. Reuse its complete replacement directly.
    stage = "hypotheses_compact"
    try:
        compact = requests.ask(stage, inputs, cache_only=True)
    except model.CacheMiss:
        try:
            return requests.ask("hypotheses", inputs)
        except model.TruncatedResponse:
            issues.append({"stage": "hypotheses", "error": "回复达到输出上限，改用紧凑格式"})
            compact = requests.ask(stage, inputs)
    else:
        issues.append({"stage": stage, "cached": True})
    return planning.expand_compact(compact)


def _verify(ctx, pair, inputs, requests, log, timings):
    with _stage(timings, "hypotheses"):
        raw = _plan(requests, inputs, log["issues"])
        proposed = planning.hypotheses(
            raw, inputs["explanation"], pair[1].revision.targets, log["issues"]
        )
    if not proposed:
        log["outside_scope"] = True
        return []
    first = next(iter(inputs["tests"]), "")
    directory = PurePosixPath(first).parent.as_posix()
    for h in proposed:
        row = {"hypothesis": h, "attempts": [], "repairs": 0}
        log["tests"].append(row)
        try:
            _exercise(ctx, pair, inputs, directory, row, requests, timings)
        except model.CacheMiss:
            row["reason"] = "缺少测试回复缓存"
        except ValueError as exc:
            row["reason"] = str(exc)
    pending = decision.candidates(log["tests"], source.added_functions(ctx, pair[1].revision))
    if not pending:
        return []
    controls = {r["hypothesis"]["id"]: r.get("test") for r in log["tests"]}
    evidence = [
        {
            "id": r["hypothesis"]["id"],
            "hypothesis": r["hypothesis"],
            "test": r["test"],
            "control": controls.get(r.get("control")),
            "new": _summary(r["new"]),
            "old": _summary(r["old"]),
        }
        for r in pending
    ]
    with _stage(timings, "review"):
        response = requests.ask(
            "review", {"explanation": inputs["explanation"], "evidence": evidence}, 2048
        )
    return decision.select(pending, response.get("reviews"), [c.revision for c in pair])


def _metrics(log):
    tests = log["tests"]
    finished = [row for row in tests if decision.comparable(row)]
    log["comparable_count"] = len(finished)
    log["unassessable"] = [r["hypothesis"]["id"] for r in tests if decision.intercepted(r)]
    log["repair_counts"] = dict(Counter(str(row["repairs"]) for row in tests))
    covered = {
        tuple(b)
        for row in tests
        for attempt in row["attempts"]
        for b in attempt.get("new", {}).get("blocks", [])
    }
    comparable = {tuple(b) for row in finished for b in row["new"]["blocks"]}
    total = sum(len(blocks) for blocks in log.get("blocks", {}).values())
    log["coverage"] = {
        "covered": len(covered),
        "total": total,
        "fraction": len(covered) / total if total else None,
        "comparable": len(comparable),
    }


def _preflight(pair, log, until, workers):
    def check(checkout, info):
        try:
            return checkout.check(info, until)
        except PreflightFailure as exc:
            info["error"] = str(exc)
            return []
        finally:
            runner._clean(checkout.repo, checkout.tree, checkout.revision.sha)

    records = log["preflight"]
    records.update(old={}, new={})
    with ThreadPoolExecutor(max_workers=min(workers, 2)) as pool:
        _, examples = pool.map(check, pair, records.values())
    errors = [f"{side} {row['error']}" for side, row in records.items() if "error" in row]
    if errors:
        raise PreflightFailure("\n".join(errors))
    return examples


def audit(
    repo: Path,
    old: str,
    new: str,
    explanation: str,
    *,
    problem: str | None = None,
    provider: model.Provider | None = None,
    cache_dir: Path = model.DEFAULT_CACHE_DIR,
    python: str | Path | None = None,
    worktrees_dir: Path | None = None,
    import_limits: runner.ImportLimits = runner.DEFAULT_IMPORT_LIMITS,
) -> dict:
    started = monotonic()
    schedule = budget.Schedule()
    requests = Requests(schedule.deadline, provider, cache_dir)
    log = {"preflight": {}, "tests": [], "issues": []}
    outcome = Diagnostics()
    timings = {}
    selected = []
    repo = repository(repo)
    with _stage(timings, "context"):
        ctx = context.collect(repo, old, new)
    try:
        with runner._checkouts(repo, (ctx.old, ctx.new), worktrees_dir) as (trees, defaults):
            with _stage(timings, "preflight"):
                try:
                    executable = runner.select_python(repo, python)
                    log["interpreter"] = runner.python_info(executable)
                    until = min(schedule.deadline, monotonic() + import_limits.budget)
                    sides = source.revisions(repo, ctx, trees)
                    log["blocks"] = sides[1].blocks
                    pair = [
                        Checkout(
                            repo,
                            tree,
                            executable,
                            revision,
                            env,
                            schedule.deadline,
                            import_limits.timeout,
                        )
                        for tree, revision, env in zip(trees, sides, defaults, strict=True)
                    ]
                    examples = _preflight(pair, log, until, import_limits.workers)
                    inputs = source.material(ctx, trees, sides, explanation, problem, examples)
                except budget.Exhausted as exc:
                    raise PreflightFailure("预检总预算耗尽") from exc
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    raise PreflightFailure(str(exc)) from exc
            selected = _verify(ctx, pair, inputs, requests, log, timings)
    except PreflightFailure as exc:
        outcome.status, outcome.reason = "无法评估", str(exc)
    except Limit:
        log["issues"].append({"stage": "budget", "error": "费用预算不足"})
    except budget.Exhausted:
        log["issues"].append({"stage": "budget", "error": "时间预算不足"})
    except model.CacheMiss:
        log["issues"].append({"stage": "cache", "error": "缺少离线回复"})
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        log["issues"].append({"stage": "execution", "error": str(exc)})
    _metrics(log)
    if log.get("outside_scope"):
        outcome.status, outcome.reason = "超出范围", "说明中没有修复承诺"
    elif not outcome.status and log["unassessable"] and not log["comparable_count"]:
        outcome.status, outcome.reason = "无法评估", decision.BLOCKED
    elif not outcome.status:
        outcome.finish(selected, log["comparable_count"])
        if not log["comparable_count"]:
            reasons = [row.get("reason") for row in log["tests"]]
            reasons.extend(issue.get("error") for issue in log["issues"])
            outcome.reason = "、".join(dict.fromkeys(filter(None, reasons))) or "没有可比较的测试"
    return {
        "engine": "tests",
        "old": ctx.old,
        "new": ctx.new,
        **outcome.outcome(selected),
        "cards": selected,
        "diagnostics": log,
        "usage": requests.summary(),
        "seconds": round(monotonic() - started, 3),
        "timings": {name: round(value, 3) for name, value in timings.items()},
    }
