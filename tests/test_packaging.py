"""The skill, the reviewer agent and the plugin manifests stay consistent."""

import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "aftermess-review" / "SKILL.md"


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    head = text.split("---\n")[1]
    return dict(line.split(": ", 1) for line in head.strip().splitlines())


def test_skill_frontmatter():
    meta = frontmatter(SKILL)
    assert meta["name"] == "aftermess-review"
    assert 50 < len(meta["description"]) < 1024


def test_agent_points_at_skill():
    agent = (ROOT / "agents" / "aftermess-reviewer.md").read_text(encoding="utf-8")
    assert frontmatter(ROOT / "agents" / "aftermess-reviewer.md")["name"] == "aftermess-reviewer"
    assert "${CLAUDE_PLUGIN_ROOT}/skills/aftermess-review/SKILL.md" in agent


def test_manifests():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "aftermess"
    assert market["plugins"][0] == {**market["plugins"][0], "name": "aftermess", "source": "./"}


def test_skill_commands_exist():
    from aftermess import session

    actions = session.parser()._subparsers._group_actions[0].choices
    text = SKILL.read_text(encoding="utf-8")
    for name in ("start", "exercise", "finish", "stop"):
        assert f"aftermess session {name}" in text
        assert name in actions


def test_install_copies(tmp_path):
    module = runpy.run_path(str(ROOT / "scripts" / "install_skill.py"))
    destination = module["install"](str(tmp_path))
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == SKILL.read_text(encoding="utf-8")
    assert module["install"](str(tmp_path)) == destination
