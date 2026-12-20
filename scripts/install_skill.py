"""Copy the aftermess-review skill into an agent's skill folder.

    python scripts/install_skill.py codex     # ~/.agents/skills
    python scripts/install_skill.py dsh       # ~/.dsh/skills
    python scripts/install_skill.py claude    # ~/.claude/skills (without the plugin)
    python scripts/install_skill.py DIR       # any other skills directory
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "skills" / "aftermess-review"
TARGETS = {
    "codex": Path("~/.agents/skills"),
    "dsh": Path("~/.dsh/skills"),
    "claude": Path("~/.claude/skills"),
}


def install(target: str) -> Path:
    root = TARGETS.get(target, Path(target)).expanduser()
    destination = root / SKILL.name
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(SKILL, destination)
    return destination


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip())
        return 2
    print(install(argv[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
