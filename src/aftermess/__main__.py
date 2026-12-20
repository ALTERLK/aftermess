"""Review a trusted local repository or run the case suite."""

import argparse
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import yaml

from . import cards, model, pipeline, regression, runner


def _checklist(argv: list[str]) -> int:
    from . import checklist

    parser = argparse.ArgumentParser(
        prog="aftermess checklist", description="Render a checklist from a saved review result"
    )
    parser.add_argument("result", type=Path, help="result.json written by audit or a session")
    parser.add_argument("--top", type=int, default=3)
    parser.add_argument("--json", action="store_true", help="Print the checklist as JSON")
    parser.add_argument("--write-tests", type=Path, help="Save the listed tests under this directory")
    parser.add_argument("--include-regression", action="store_true")
    args = parser.parse_args(argv)
    built = checklist.build(checklist.load(args.result), args.top)
    if args.write_tests:
        checklist.write_tests(built, args.write_tests, args.include_regression)
    print(json.dumps(built, ensure_ascii=False, indent=1) if args.json else checklist.render(built))
    return 0


def main(argv: list[str] | None = None, **options) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["session"]:
        from . import session

        return session.cli(argv[1:])
    if argv[:1] == ["checklist"]:
        return _checklist(argv[1:])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--python", help="Interpreter for both revisions")
    common.add_argument(
        "--import-timeout",
        type=float,
        default=runner.ImportLimits.timeout,
        help="Seconds per module import (default: 60)",
    )
    common.add_argument(
        "--preflight-budget",
        type=float,
        default=runner.ImportLimits.budget,
        help="Shared import budget per case in seconds (default: 180)",
    )
    common.add_argument(
        "--preflight-workers",
        type=int,
        default=runner.ImportLimits.workers,
        help="Concurrent private import checkouts (default: 4)",
    )
    common.add_argument("--cache-dir", type=Path, default=model.DEFAULT_CACHE_DIR)
    common.add_argument(
        "--include-side-effects",
        action="store_true",
        help="Also check ordinary usage and guarantees of unchanged behavior",
    )
    common.add_argument(
        "--plan-only",
        action="store_true",
        help="Run both revisions and report claims, inputs and raw observations without review",
    )
    common.add_argument(
        "--include-plan",
        type=Path,
        action="append",
        help="Keep verified observations for the same revisions from an earlier plan report (repeatable)",
    )
    parser = argparse.ArgumentParser(prog="aftermess", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    sample = commands.add_parser("demo", help="Run the synthetic offline review (default)")
    sample.add_argument(
        "--reproduce", action="store_true", help="Call both examples directly in both revisions"
    )
    audit = commands.add_parser("audit", parents=[common], help="Review two commits")
    audit.add_argument(
        "--engine",
        choices=("probes", "tests"),
        default="probes",
        help="Use the existing probes or exercise claimed fixes with generated tests",
    )
    audit.add_argument("--problem-statement", help="Optional task context for the tests engine")
    audit.add_argument("repo", type=Path)
    audit.add_argument("old")
    audit.add_argument("new")
    audit.add_argument("explanation", help="Original explanation text")
    cases = Path("validation/cases")
    single = commands.add_parser("case", parents=[common], help="Review one case directory or ID")
    single.add_argument("case", type=Path)
    batch = commands.add_parser("regression", parents=[common], help="Review c01 through c16")
    batch.add_argument("cases", nargs="?", type=Path, default=cases)
    batch.add_argument("--case", action="append", dest="ids", help="Select a case, repeatable")
    batch.add_argument("--report", type=Path, help="Write a Markdown summary of case outcomes")
    batch.add_argument(
        "--from-plan",
        type=Path,
        help="Review a saved regression --plan-only report without calling a provider or running probes",
    )
    args = parser.parse_args(argv or ["demo"])
    if args.action == "demo":
        from . import demo

        try:
            data = demo.launch(args.reproduce)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Demo failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    options.setdefault("python", args.python)
    options.setdefault("cache_dir", args.cache_dir)
    if args.include_side_effects:
        options["include_side_effects"] = True
    if args.include_plan:
        options["include_plans"] = tuple(args.include_plan)
    if args.plan_only:
        options["plan_only"] = True
    try:
        limits = runner.ImportLimits(
            args.import_timeout, args.preflight_budget, args.preflight_workers
        )
        if limits != runner.DEFAULT_IMPORT_LIMITS:
            options.setdefault("import_limits", limits)
        offline = args.action == "regression" and args.from_plan is not None
        with nullcontext() if offline else model.local_settings(Path(".env")):
            result = _run(args, cases, options)
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        subprocess.SubprocessError,
        yaml.YAMLError,
    ) as exc:
        print(f"Review failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _run(args, cases: Path, options: dict) -> dict:
    if args.action == "audit":
        if args.engine == "tests":
            from .verification import engine

            if args.include_plan or args.include_side_effects or args.plan_only:
                raise ValueError("The tests engine accepts only fresh repair checks")
            return engine.audit(
                args.repo,
                args.old,
                args.new,
                args.explanation,
                problem=args.problem_statement,
                **options,
            )
        if args.problem_statement is not None:
            raise ValueError("--problem-statement requires --engine tests")
        log = pipeline.Diagnostics()
        selected = pipeline.audit(
            args.repo, args.old, args.new, args.explanation, diagnostics=log, **options
        )
        if isinstance(selected, pipeline.PlanReport):
            return selected.as_dict()
        result = {**log.outcome(selected), "cards": [cards.as_dict(c) for c in selected]}
        if log.as_dict():
            result["diagnostics"] = log.as_dict()
        return result
    if args.action == "case":
        if args.case.is_dir():
            case = regression.run_case(args.case, **options)
        else:
            case = regression.evaluate(cases, case_ids=[str(args.case)], **options).cases[0]
        return case.as_dict()
    if args.report and args.plan_only:
        raise ValueError("--report requires a completed review, not --plan-only")
    report = regression.evaluate(args.cases, case_ids=args.ids, from_plan=args.from_plan, **options)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report.markdown(), encoding="utf-8")
    return report.as_dict()


if __name__ == "__main__":
    raise SystemExit(main())
