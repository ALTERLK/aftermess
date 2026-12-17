"""Local paths and shared Git operations for the validation commands."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

VALIDATION = Path(__file__).resolve().parents[1]
WORKTREES = VALIDATION.parent / ".worktrees"


def now():
    return datetime.now(UTC).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def git(repo, *args):
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, timeout=120, stdin=subprocess.DEVNULL
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def repository(path):
    return Path(git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve()


def resolve_commit(repo, ref):
    return (
        git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    )


def cli(main):
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        sys.exit(str(exc))
