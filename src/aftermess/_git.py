"""Shared local repository and object access."""

import subprocess
from collections.abc import Iterable
from pathlib import Path

_DEPENDENCIES = frozenset(
    {
        ".venv",
        "venv",
        ".tox",
        ".nox",
        "__pypackages__",
        "site-packages",
        "dist-packages",
        "node_modules",
        "third_party",
        "third-party",
        "vendor",
        "vendored",
        "_vendor",
    }
)


def project_sources(tracked: Iterable[str]) -> set[str]:
    """Select project Python paths from the index or a committed tree before reading blobs."""
    candidates = set()
    environments = set()
    for path in tracked:
        if path.endswith(".py"):
            candidates.add(path)
        elif path.rpartition("/")[2].casefold() == "pyvenv.cfg":
            environments.add(path.rpartition("/")[0])
    if "" in environments:
        return set()
    result = set()
    for path in candidates:
        parent = ""
        for part in path.split("/")[:-1]:
            parent = f"{parent}/{part}" if parent else part
            if part.casefold() in _DEPENDENCIES or parent in environments:
                break
        else:
            result.add(path)
    return result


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
