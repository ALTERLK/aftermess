"""Check that the development environment can load the local package."""

from pathlib import Path

import aftermess


def test_imports_local_package() -> None:
    root = Path(__file__).resolve().parents[1]
    assert Path(aftermess.__file__).resolve().parent == root / "src" / "aftermess"
