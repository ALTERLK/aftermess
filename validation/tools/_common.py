"""Local paths and shared Git operations for the validation commands."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

from aftermess._git import git as git
from aftermess._git import repository as repository
from aftermess._git import resolve_commit as resolve_commit

VALIDATION = Path(__file__).resolve().parents[1]
WORKTREES = VALIDATION.parent / ".worktrees"


def now():
    return datetime.now(UTC).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cli(main):
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        sys.exit(str(exc))
