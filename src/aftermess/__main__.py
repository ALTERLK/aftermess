"""Review a trusted local repository or run the case suite."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import yaml

from . import cards, model, pipeline, regression


def main(argv: list[str] | None = None, **options) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--python", help="Interpreter for both revisions")
    common.add_argument("--cache-dir", type=Path, default=model.DEFAULT_CACHE_DIR)
    parser = argparse.ArgumentParser(prog="aftermess", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    audit = commands.add_parser("audit", parents=[common], help="Review two commits")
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
    args = parser.parse_args(argv)
    options.setdefault("python", args.python)
    options.setdefault("cache_dir", args.cache_dir)
    try:
        if args.action == "audit":
            selected = pipeline.audit(args.repo, args.old, args.new, args.explanation, **options)
            result = {"cards": [cards.as_dict(c) for c in selected]}
        elif args.action == "case":
            if args.case.is_dir():
                case = regression.run_case(args.case, **options)
            else:
                case = regression.evaluate(cases, case_ids=[str(args.case)], **options).cases[0]
            result = case.as_dict()
        else:
            result = regression.evaluate(args.cases, case_ids=args.ids, **options).as_dict()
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


if __name__ == "__main__":
    raise SystemExit(main())
