"""Import targets and run public commands with the same revision-local package rules."""

import ast
import json
import os
import shutil
from pathlib import Path

import pytest

from aftermess import adapters, context, pipeline, regression, resources, runner
from aftermess.schema import Plan, Probe


def stage(box, file, code):
    path = box.repo / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode())
    box.git("add", "--", file)


def scripts(box, ctx, *plans):
    paths = []
    for i, plan in enumerate(plans):
        path = box.root / f"probe{i}.py"
        path.write_bytes(adapters.render(Probe(plan, plan.args, {}), ctx).encode())
        paths.append(path)
    return runner.run_pair(box.repo, ctx.old, ctx.new, paths)


@pytest.mark.parametrize(
    "directory,init,relative,package",
    [
        ("src", False, True, "src"),
        ("src", True, False, "src"),
        ("src/pkg", True, True, "pkg"),
        ("3rd-party/labels", True, True, "3rd-party.labels"),
    ],
)
def test_package_context_survives_import_and_command_dispatch(
    box, directory, init, relative, package
):
    if init:
        stage(box, f"{directory}/__init__.py", "")
    stage(box, f"{directory}/helper.py", "tag = 'item'\n")
    file = f"{directory}/command.py"
    common = "from .helper import tag\n" if relative else "tag = 'item'\n"
    code = (
        common
        + """\
import sys
def label():
    return [tag, __package__, __spec__.name, 1]
if __name__ == "__main__":
    print(*label(), sys.argv[1])
"""
    )
    stage(box, file, code)
    old = box.commit("pass\n", "Original")
    stage(box, file, code.replace(", 1]", ", 2]"))
    new = box.commit("pass\n", "Revised")
    (box.repo / file).write_bytes(b"raise AssertionError('live file')\n")
    ctx = context.collect(box.repo, old, new)
    (target,) = ctx.targets
    assert all(row["ok"] for row in runner.preflight(box.repo, ctx))
    entry = next(e for e in ctx.entries if e.adapter == "cli")
    direct = Plan(target.id)
    command = Plan(target.id, adapter="cli", entry=entry.id, args=["one two"])
    scene = Plan(target.id, adapter="scenario", args=[{"op": "cli", "args": ["one two"]}] * 2)
    call, cli, sequence = scripts(box, ctx, direct, command, scene)
    for i, side in enumerate(("old", "new"), 1):
        module = package + ".command"
        for run in getattr(call, side):
            assert json.loads(run["stdout"]) == ["item", package, module, i]
        for cmd, batch in zip(getattr(cli, side), getattr(sequence, side), strict=True):
            result = json.loads(cmd["stdout"])
            assert result == {
                "exit_code": 0,
                "stdout": f"item {package} {module} {i} one two\n",
                "stderr": "",
            }
            assert json.loads(batch["stdout"]) == [result, result]


@pytest.mark.parametrize("version", ["3.9", "3.10"])
def test_target_interpreter_import_async_watch_and_command(box, version):
    key = "AFTERMESS_TEST_PYTHON" + version.replace(".", "")
    executable = os.environ.get(key) or shutil.which("python" + version)
    if not executable:
        pytest.skip(f"Set {key} to exercise Python {version}")
    source = """\
class Ledger:
    def enter(self, units):
        return units

async def count():
    return Ledger().enter(4)

if __name__ == "__main__":
    import asyncio
    print(asyncio.run(count()))
"""
    file = "7notes/summary.py"
    stage(box, file, source)
    old = box.commit("pass\n", "Count units")
    stage(box, file, source.replace("enter(4)", "enter(9)"))
    new = box.commit("pass\n", "Adjust count")
    ctx = context.collect(box.repo, old, new)
    checks = runner.preflight(box.repo, ctx, python=executable)
    assert len(checks) == 2 and all(row["ok"] for row in checks), checks
    (target,) = ctx.targets
    command = next(e for e in ctx.entries if e.adapter == "cli")
    watch = {"class": "Ledger", "method": "enter", "parameters": ["units"]}
    scripts = []
    for plan in [Plan(target.id, watch=watch), Plan(target.id, adapter="cli", entry=command.id)]:
        path = box.root / f"{plan.adapter}.py"
        path.write_bytes(adapters.render(Probe(plan, [], {}), ctx).encode())
        scripts.append(path)
    call, cli = runner.run_pair(box.repo, old, new, scripts, python=executable)
    for pair in (call, cli):
        assert pair.python_version.startswith(version + ".")
        assert pair.stable and pair.observed == "changed", pair
    for side, value in [("old", 4), ("new", 9)]:
        assert json.loads(getattr(call, side)[0]["stdout"]) == [{"units": value}]
        assert json.loads(getattr(cli, side)[0]["stdout"])["stdout"] == f"{value}\n"


def test_layout_is_per_revision_and_imports_are_checked_once_per_module(box):
    path = "src/labels.py"
    stage(box, path, "def first(): return __name__\ndef second(): return 1\n")
    old = box.commit("from labels import first\nfirst()\n", "Before")
    stage(box, "src/__init__.py", "")
    stage(box, path, "def first(): return str(__name__)\ndef second(): return 2\n")
    new = box.commit("from src.labels import first\nfirst()\n", "After")
    ctx = context.collect(box.repo, old, new)
    assert len(ctx.targets) == 2
    target = next(t for t in ctx.targets if t.function == "first")
    assert {c.revision for c in target.call_sites} == {old, new}
    checks = runner.preflight(box.repo, ctx)
    assert [c["module"] for c in checks] == ["labels", "src.labels"]
    assert all(c["origin"] == path and c["ok"] for c in checks)
    (pair,) = scripts(box, ctx, Plan(target.id))
    assert [json.loads(side[0]["stdout"]) for side in (pair.old, pair.new)] == [
        "labels",
        "src.labels",
    ]


def test_preflight_imports_every_module_both_sides_before_any_request(box, offline):
    stage(box, "extra.py", "import missing_reader\ndef read(): return 1\n")
    old = box.commit("import missing_sample_dependency\ndef parse(): return 1\n", "Before")
    stage(box, "extra.py", "def read(): return 2\n")
    new = box.commit("def parse(): return 2\n", "After")
    opts = offline()
    destination = box.root / "trees"
    report = pipeline.audit(
        box.repo, old, new, "Revised.", worktrees_dir=destination, plan_only=True, **opts
    ).as_dict()
    assert report["status"] == "无法评估"
    assert "旧版 sample" in report["reason"] and "ModuleNotFoundError" in report["reason"]
    assert "missing_sample_dependency" in report["reason"]
    assert [(row["side"], row["module"], row["ok"]) for row in report["imports"]] == [
        ("old", "extra", False),
        ("old", "sample", False),
        ("new", "extra", True),
        ("new", "sample", True),
    ]
    assert not report["plans"] and not report["claims"]
    assert {i["function"] for i in report["unavailable_targets"]} == {
        "extra.py:read",
        "sample.py:parse",
    }
    opts["provider"].assert_not_called()
    assert not opts["cache_dir"].exists()
    assert not list(destination.iterdir()) and box.worktrees().count(b"worktree ") == 1


def test_partial_import_failure_keeps_healthy_claim_and_records_blocked_claim(box, offline):
    stage(box, "extra.py", "def clean(x): return x\n")
    old = box.commit("import missing_sample_dependency\ndef parse(): return 1\n", "Before")
    stage(box, "extra.py", "def clean(x): return x.strip()\n")
    new = box.commit("def parse(): return 2\n", "After")
    ids = {t.function: t.id for t in context.collect(box.repo, old, new).targets}
    text = "Fix padded names. Repair parsing."
    opts = offline(
        {
            "claims": [
                dict(
                    id="a",
                    target=ids["clean"],
                    kind="fix",
                    quote="Fix padded names.",
                    scope="names",
                    property="strips spaces",
                ),
                dict(
                    id="b",
                    target=ids["parse"],
                    kind="fix",
                    quote="Repair parsing.",
                    scope="values",
                    property="no error",
                ),
            ]
        },
        {
            "plans": [
                dict(
                    claim_id="a",
                    args=[" n "],
                    check={"op": "equals", "value": "n"},
                    mutations=[{"path": "args[0]", "op": "space"}],
                ),
                dict(claim_id="a", args=["plain"], check={"op": "equals", "value": "plain"}),
            ]
        },
    )
    raw = pipeline.audit(box.repo, old, new, text, plan_only=True, **opts).as_dict()
    assert {row["function"] for row in raw["plans"]} == {"clean"}
    assert [c["id"] for c in raw["claims"]] == ["a"]
    (failure,) = raw["unavailable_targets"]
    assert failure["function"] == "sample.py:parse"
    assert "旧版 sample" in failure["reason"] and "missing_sample_dependency" in failure["reason"]
    (excluded,) = raw["excluded_claims"]
    assert excluded["status"] == failure["status"] == "无法评估"
    assert excluded["claim"]["id"] == "b"
    log = pipeline.Diagnostics()
    cards = regression._recorded(raw, {"parent": old, "commit": new}, text, log)
    assert log.status == "已检查无卡" and log.comparable_count == 3
    assert log.unavailable_targets == [failure] and log.excluded_claims == [excluded]
    md = regression.Report([regression.CaseResult("sample", cards, diagnostics=log)]).markdown()
    assert "无法评估" in md and "Repair parsing." in md and "sample.py:parse" in md
    assert box.worktrees().count(b"worktree ") == 1


def test_preflight_checks_existing_module_when_only_the_function_is_new(box):
    old = box.commit("raise SystemExit(0)\n", "Before")
    stage(box, "fresh.py", "def another(): return 1\n")
    new = box.commit("def parse(): return 1\n", "After")
    checks = runner.preflight(box.repo, context.collect(box.repo, old, new))
    # Exiting successfully is not proof that the module finished importing.
    assert [r["module"] for r in checks] == ["sample", "fresh", "sample"]
    assert not checks[0]["ok"] and "退出码 0" in checks[0]["reason"]
    assert all(c["ok"] for c in checks[1:])


def test_setup_failure_skips_model_and_runner(box, offline):
    old = box.commit("def first(): return 1\n", "Original")
    new = box.commit("def first(): return 2\n", "Revised")
    opts = offline()
    log = pipeline.Diagnostics()
    missing = Path(box.root, "missing-interpreter")
    assert not pipeline.audit(
        box.repo, old, new, "Review.", diagnostics=log, python=missing, **opts
    )
    assert log.status == "无法评估" and "missing-interpreter" in log.reason
    opts["provider"].assert_not_called()


def test_package_qualified_project_client_is_not_an_external_service():
    files = {
        "src/__init__.py": ast.parse(""),
        "src/service.py": ast.parse("class LocalClient: pass"),
        "src/main.py": ast.parse(
            "from src.service import LocalClient\nLocalClient().chat.completions.create()"
        ),
    }
    _, services, _ = resources.catalog(files, files)
    assert not services


def test_invalid_package_initializer_does_not_fall_back_to_bare_imports(box, offline):
    stage(box, "src/__init__.py", "")
    stage(box, "src/sub.py", "def active(): return 1\n")
    old = box.commit("pass\n", "Before")
    stage(box, "src/__init__.py", "if:\n")
    stage(box, "src/sub.py", "def active(): return 2\n")
    new = box.commit("pass\n", "After")
    log = pipeline.Diagnostics()
    opts = offline()
    assert not pipeline.audit(box.repo, old, new, "Revised.", diagnostics=log, **opts)
    assert log.status == "无法评估" and "新版 src.sub" in log.reason
    assert "SyntaxError" in log.reason
    opts["provider"].assert_not_called()
