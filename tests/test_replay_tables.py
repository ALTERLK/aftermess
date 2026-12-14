"""Offline status replay uses a synthetic cache and no target repository."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def commands():
    yield [sys.executable, "-I", "-B", "-X", "utf8", SCRIPTS / "replay.py"]
    if pwsh := shutil.which("pwsh"):
        yield [pwsh, "-NoProfile", "-NonInteractive", "-File", SCRIPTS / "replay.ps1"]
    if os.name == "nt":
        shell = Path(shutil.which("git")).resolve().parents[1] / "bin/bash.exe"
        if shell.exists():
            yield [shell, (SCRIPTS / "replay.sh").as_posix()]
    elif bash := shutil.which("bash"):
        yield [bash, SCRIPTS / "replay.sh"]


def cache(tmp_path, rows, *, historical=False):
    repo = tmp_path / "本地 archive"
    root = repo / ".local" / "replay"
    root.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode()
    (root / "samples.json").write_bytes(data.replace(b"\n", b"\r\n"))
    group = dict(
        title="Samples",
        revision="a" * 40,
        historical=historical,
        count=len(rows),
        file="samples.json",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    (root / "index.json").write_bytes(json.dumps({"version": 1, "groups": [group]}).encode())
    return repo


def invoke(repo, command=None):
    cmd = command or next(commands())
    return subprocess.run(
        [*cmd, repo.as_posix()],
        cwd=repo.parent,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
        env={k: v for k, v in os.environ.items() if not k.startswith("AFTERMESS_")},
    )


def row(name, **data):
    return dict({"id": name, "executed": [], "excluded": {}, "candidates": {}}, **data)


@pytest.mark.parametrize("command", list(commands()))
def test_offline_commands_from_outside_checkout(command, tmp_path):
    rows = [
        row(
            "first",
            executed=["a", "b", "c"],
            excluded={"b": "不稳定"},
            candidates={"a": "出卡", "c": "同源"},
            references=["r", "s"],
            links={"r": "a"},
        ),
        row("second", executed=["d"], excluded={"d": "无法评估：导入失败"}),
        row("third", executed=["e"], excluded={"e": "无法评估：调用签名不匹配"}),
        row("fourth", stop="no_function"),
        row("fifth", stop="interrupted"),
        row("sixth", executed=["f"], candidates={"f": "证据不足"}),
    ]
    repo = cache(tmp_path, rows, historical=True)
    out = invoke(repo, command)
    assert out.returncode == 0, out.stderr
    assert "按旧记录推算状态" in out.stdout
    for sample, state in zip(
        rows, ("有卡", "无法评估", "未覆盖", "超出范围", "未执行", "已检查无卡"), strict=True
    ):
        assert f"| {sample['id']} | {state} |" in out.stdout
    assert "| 合计 | 6 例 | 6 | 3 | 1 | 1/2 |" in out.stdout
    assert sorted(p.name for p in repo.rglob("*") if p.is_file()) == ["index.json", "samples.json"]


def test_missing_or_edited_cache_produces_no_table(tmp_path):
    repo = cache(tmp_path, [row("sample")])
    path = repo / ".local/replay/samples.json"
    path.write_bytes(b"[]")
    modified = invoke(repo)
    assert modified.returncode and not modified.stdout
    assert "Checksum mismatch" in modified.stderr
    path.unlink()
    missing = invoke(repo)
    assert missing.returncode and not missing.stdout and "samples.json" in missing.stderr


@pytest.mark.parametrize(
    "bad",
    [
        row("dup", executed=["p", "p"]),
        row("excluded", executed=["p"], excluded={"p": "超时"}, candidates={"p": "出卡"}),
        row("extra", executed=["p"], candidates={"other": "出卡"}),
        row("orphan", references=["ref"], links={"ref": "x"}),
        row("interrupted", stop="interrupted", executed=["p"]),
    ],
)
def test_inconsistent_records_are_rejected(tmp_path, bad):
    result = invoke(cache(tmp_path, [bad]))
    assert result.returncode == 1 and "无法重算" in result.stderr and not result.stdout
