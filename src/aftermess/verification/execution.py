"""Collect and execute tests in clean temporary revisions, with a single case deadline."""

import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from .. import budget, context, runner
from . import substitutions
from .decision import BLOCKED, environment_failure, offline_blocked
from .source import Revision, configuration


class PreflightFailure(Exception):
    """A broken environment or an import from outside the selected revision."""


def _details(directory: Path) -> dict:
    result = directory / "result.json"
    if not result.is_file() or result.is_symlink():
        return {}
    data = json.loads(result.read_bytes())
    for child in sorted(directory.glob("*.child")):
        if child.is_symlink() or not child.stat().st_size:
            data["errors"].append("Missing command observation")
            continue
        extra = json.loads(child.read_bytes())
        if extra.get("offline_blocked"):
            data["offline_blocked"] = True
        data["imports"].update(extra["imports"])
        data.setdefault("rejected_options", []).extend(extra.get("rejected_options", ()))
        for field in ("lines", "entered"):
            for file, lines in extra.get(field, {}).items():
                data[field][file] = sorted(set(lines) | set(data[field].get(file, [])))
        data["errors"].extend(e for e in extra["errors"] if e.startswith("Module outside"))
    return data


def _observe(run, data, revision, generated):
    phases = data.get("phases", [])
    failed = next((p for p in phases if p["outcome"] == "failed"), {})
    error = data.get("failures", {}).get(failed.get("phase"), data.get("collection_failure", {}))
    lines = data.get("lines", {})
    hits = [
        [path, start, end]
        for path, blocks in revision.blocks.items()
        for start, end in blocks
        if any(start <= n <= end for n in lines.get(path, []))
    ]
    frames = error.get("frames", [])
    project = [
        f for f in frames if f["file"] in revision.modules and not context._is_test(f["file"])
    ]
    reason = "\n".join(data.get("errors", [])) or run["message"] or failed.get("tail", "")
    status = "invalid"
    if run["timeout"]:
        status, reason = "timeout", "测试超时"
    elif data.get("errors") or run["exit_code"] or data.get("returncode") not in (0, 1):
        reason = reason or run["stdout"][-1500:] or "无测试结果"
    elif len(data["items"]) != 1 or any(p["outcome"] == "skipped" for p in phases):
        reason = reason or "没有执行唯一的测试"
    elif not failed and any(p["phase"] == "call" for p in phases):
        status = "passed"
    elif failed.get("phase") == "call" and error:
        last = frames[-1] if frames else {}
        if error["exception"] not in ("ImportError", "ModuleNotFoundError") and (
            (project and project[-1] == last)
            or (last.get("file") == generated and error["exception"] == "AssertionError")
        ):
            status = "failed"
    result = {
        **run,
        **error,
        "status": status,
        "tail": reason[-4000:],
        "blocks": hits,
        "entered": data.get("entered", {}),
        "project_error": bool(project and project[-1] == frames[-1]),
        "changed_frame": any(f["file"] in revision.blocks for f in project),
        "imports": data.get("imports", {}),
        "import_files": data.get("import_files", {}),
        "stubs": data.get("stubs", {}),
        "exit_code": data.get("returncode", run["exit_code"]),
    }
    if data.get("rejected_options"):
        result["rejected_options"] = sorted(set(data["rejected_options"]))
    if data.get("offline_blocked") or offline_blocked(result):
        result.update(status="invalid", offline_blocked=True)
        result["tail"] = result["tail"] or BLOCKED
    return result


@dataclass
class Checkout:
    repo: Path
    tree: Path
    python: Path
    revision: Revision
    defaults: dict
    deadline: float
    timeout: float

    def invoke(self, nodes, *, collect=False, stubs=(), generated="", source="", deadline=None):
        started = monotonic()
        limit = min(self.deadline, deadline or self.deadline)
        if not budget.remaining(limit):
            raise budget.Exhausted
        runner._clean(self.repo, self.tree, self.revision.sha)
        spec = {
            "config": configuration(self.tree),
            "modules": self.revision.modules,
            "targets": self.revision.targets,
            "nodes": list(nodes),
            "collect": collect,
            "stubs": stubs,
        }
        if generated:
            for name in stubs:
                substitutions.check(name, self.revision.protected)
            path = self.tree / generated
            if not path.resolve().is_relative_to(self.tree) or path.exists():
                raise ValueError("Generated test path is unavailable")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(source)
        try:
            with TemporaryDirectory(dir=self.tree.parent) as tmp:
                directory = Path(tmp)
                (directory / "request.json").write_text(json.dumps(spec), encoding="utf-8")
                script = directory / "invoke.py"
                code = runner.harness(
                    ("_external", "verification/_commands", "verification/_worker")
                )
                script.write_text(code + "\nexecute(_offline, Entries)\n", encoding="utf-8")
                remaining = budget.remaining(limit)
                if not remaining:
                    raise budget.Exhausted
                raw = runner.run_once(
                    script,
                    self.tree,
                    self.python,
                    self.repo,
                    defaults=self.defaults,
                    timeout=min(self.timeout, remaining),
                )
                data = _details(directory) if not raw["timeout"] else {}
        finally:
            if generated:
                path.unlink(missing_ok=True)
        result = _observe(raw, data, self.revision, generated)
        result["seconds"] = round(monotonic() - started, 3)
        if collect:
            result.update(items=data.get("items", []), config=data.get("config", ""))
            if "returncode" not in data or data.get("errors") or offline_blocked(result):
                result["status"] = "collection_error"
            elif data["returncode"] in (0, 5):
                result["status"] = "collected"
                result["tail"] = ""
        for reason in data.get("errors", []):
            if reason.startswith("Module outside"):
                raise PreflightFailure(reason)
        return result

    def check(self, log, deadline):
        """Let native test discovery resolve the checkout's configuration and fixtures."""
        collection = self.invoke(self.revision.related, collect=True, deadline=deadline)
        if (
            self.revision.related
            and collection["exit_code"] == 5
            and not collection["items"]
            and not offline_blocked(collection)
        ):
            collection = self.invoke([], collect=True, deadline=deadline)
        items = collection.pop("items")
        log.update(collection=collection, count=len(items), runs=[])
        if offline_blocked(collection):
            raise PreflightFailure(BLOCKED)
        if collection["status"] != "collected":
            raise PreflightFailure(collection["tail"] or "测试收集失败")
        if not items:
            log["note"] = "仓库未收集到测试，继续检查"
            return []
        # A directory shared by a suite fixture can make every item in that file fail.
        first = {}
        for node in items:
            first.setdefault(node.split("::", 1)[0], node)
        choices = dict.fromkeys([*first.values(), *items])
        blocked = []
        for node in list(choices)[:3]:
            result = self.invoke([node], deadline=deadline)
            log["runs"].append({"node": node, **result})
            if offline_blocked(result):
                raise PreflightFailure(BLOCKED)
            if result.get("outside_checkout"):
                blocked.append(result["message"])
                continue
            if (
                result["status"] == "passed"
                or (result["status"] == "failed" and not environment_failure(result))
                or result.get("exception") == "AssertionError"
            ):
                return [p for p in first if p in self.revision.modules][:3]
            if result["tail"] != "没有执行唯一的测试":
                raise PreflightFailure(result["tail"] or "已有测试未能执行")
        raise PreflightFailure("、".join(dict.fromkeys(blocked)) or "候选测试均被跳过")
