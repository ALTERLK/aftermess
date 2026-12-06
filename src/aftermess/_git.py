"""Shared local repository and object access."""

import subprocess
from pathlib import Path


def git(repo: str | Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        timeout=120,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def repository(path: str | Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve()


def resolve_commit(repo: Path, ref: str) -> str:
    return (
        git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    )
