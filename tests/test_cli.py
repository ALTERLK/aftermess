import io
import json
import os
import sys
from unittest.mock import Mock

import pytest

from aftermess import __main__ as cli
from aftermess import demo, model, pipeline


@pytest.fixture(autouse=True)
def isolated_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_local_settings_are_scoped_and_environment_takes_precedence(
    tmp_path, monkeypatch, capsys, offline, simulated_checkout
):
    from aftermess.schema import Pair

    monkeypatch.delenv("AFTERMESS_BASE_URL")
    monkeypatch.delenv("AFTERMESS_API_KEY")
    monkeypatch.setenv("AFTERMESS_MODEL", "override")
    (tmp_path / ".env").write_text(
        "# comment\n\nAFTERMESS_BASE_URL = 'https://local.invalid/v1'\n"
        'AFTERMESS_MODEL="ignored"\nexport AFTERMESS_API_KEY="fake=credential#test"\n'
        "UNRELATED_SETTING=ignored\n",
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(
        pipeline.runner,
        "run_pair",
        lambda repo, old, new, paths, **kwargs: [
            Pair(p.name, [], [], True, "unchanged", False, "", "") for p in paths
        ],
    )
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [x]} for x in "ab"]})
    assert (
        cli.main(
            ["audit", ".", "a", "b", "message", "--plan-only", "--include-side-effects"], **opts
        )
        == 0
    )
    assert opts["provider"].call_count == 2
    for call in opts["provider"].call_args_list:
        url, key, body = call.args
        assert url == "https://local.invalid/v1/chat/completions"
        assert key == "fake=credential#test"
        assert body["model"] == "override"
    io = capsys.readouterr()
    assert "fake=credential" not in io.out + io.err
    assert len(json.loads(io.out)["plans"]) == 2
    assert "UNRELATED_SETTING" not in os.environ and "AFTERMESS_API_KEY" not in os.environ
    with pytest.raises(ValueError, match="AFTERMESS_API_KEY"):
        model._setting("AFTERMESS_API_KEY")


def test_environment_key_wins_even_when_empty(tmp_path, monkeypatch, offline):
    path = tmp_path / ".env"
    path.write_text("AFTERMESS_API_KEY=unused\n", encoding="utf-8")
    with model.local_settings(path):
        assert model._setting("AFTERMESS_API_KEY") == "placeholder"
        monkeypatch.setenv("AFTERMESS_API_KEY", "")
        with pytest.raises(ValueError, match="AFTERMESS_API_KEY"):
            model._setting("AFTERMESS_API_KEY")


def _demo_output(monkeypatch, data, encoding, terminal=False):
    """The bytes that `aftermess demo` writes to a pipe or a terminal with this encoding."""
    out = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    monkeypatch.setattr(out, "isatty", lambda: terminal)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(demo, "launch", lambda reproduce: data)
    assert cli.main(["demo"]) == 0
    out.flush()
    return out.buffer.getvalue()


@pytest.mark.parametrize("encoding", ["cp1252", "gbk", "utf-8"])
@pytest.mark.parametrize("text", ["有卡", "有卡 🙂", "\udcff"])
def test_piped_output_is_json_for_other_programs(monkeypatch, encoding, text):
    assert json.loads(_demo_output(monkeypatch, {"status": text}, encoding)) == {"status": text}


@pytest.mark.parametrize("encoding, terminal", [("utf-8", True), ("gbk", True), ("utf-8", False)])
def test_chinese_stays_readable_in_a_terminal_and_in_utf_8(monkeypatch, encoding, terminal):
    output = _demo_output(monkeypatch, {"status": "有卡"}, encoding, terminal)
    assert "有卡" in output.decode(encoding)


def test_audit_command_passes_arguments_and_prints_json(monkeypatch, capsys, tmp_path):
    audit = Mock(return_value=[])
    monkeypatch.setattr(pipeline, "audit", audit)
    result = cli.main(
        [
            "audit",
            str(tmp_path),
            "a",
            "b",
            "an explanation",
            "--python",
            "other",
            "--cache-dir",
            str(tmp_path),
        ]
    )
    assert result == 0
    assert json.loads(capsys.readouterr().out) == {"status": "已检查无卡", "cards": []}
    audit.assert_called_once_with(
        tmp_path,
        "a",
        "b",
        "an explanation",
        python="other",
        cache_dir=tmp_path,
        diagnostics=pipeline.Diagnostics(),
    )


def test_case_directory_id_and_regression_with_cached_fake_model(
    monkeypatch, capsys, tmp_path, offline, simulated_checkout
):
    root = tmp_path / "validation" / "cases"
    dirs = []
    for i in range(1, 17):
        folder = root / f"c{i:02d}_repo_commit"
        folder.mkdir(parents=True)
        (folder / "meta.yaml").write_bytes(b"repo: sample\nparent: a\ncommit: b\n")
        (folder / "explanation.md").write_bytes(b"Explanation")
        dirs.append(folder)
    monkeypatch.chdir(tmp_path)
    from aftermess.schema import Pair

    monkeypatch.setattr(
        pipeline.runner,
        "run_pair",
        lambda *a, **kw: [
            Pair(f"p{i:03d}.py", [], [], True, "unchanged", False, "", "") for i in [1, 2]
        ],
    )
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [x]} for x in ["x", "y"]]})
    opts.update(
        include_side_effects=True, normalize=lambda p, c, **kw: p, compare=lambda *args: None
    )
    for spec in ("c05", str(dirs[4])):
        assert cli.main(["case", spec], **opts) == 0
        row = json.loads(capsys.readouterr().out)
        assert (row["id"], row["status"], row["cards"]) == (dirs[4].name, "已检查无卡", [])
        assert row["diagnostics"]["comparable_count"] == 2
        assert len(row["diagnostics"]["imports"]) == 2
    assert cli.main(["regression", "--case", "c05", "--case", "c13"], **opts) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["cases"]] == [
        dirs[i].name for i in (4, 12)
    ]
    assert cli.main(["regression"], **opts) == 0
    assert len(json.loads(capsys.readouterr().out)["cases"]) == 16
    assert opts["provider"].call_count == 2


def test_missing_case_and_unfinished_review_report_failure(monkeypatch, capsys, tmp_path):
    assert cli.main(["regression", str(tmp_path)]) == 1
    assert "c01" in capsys.readouterr().err
    monkeypatch.setattr(pipeline, "audit", Mock(side_effect=NotImplementedError("review pending")))
    assert cli.main(["audit", ".", "a", "b", "message"]) == 1
    io = capsys.readouterr()
    assert "review pending" in io.err and not io.out


def test_plan_only_case_and_regression_skip_labels_and_review(box, offline, monkeypatch, capsys):
    before = box.commit("def clean(s): return s\n", "Before")
    after = box.commit("def clean(s): return s.strip()\n", "After")
    case = box.root / "validation" / "cases" / "c01_demo"
    case.mkdir(parents=True)
    (case / "meta.yaml").write_text(
        f"repo: '{box.repo.as_posix()}'\nparent: {before}\ncommit: {after}\n", encoding="utf-8"
    )
    (case / "explanation.md").write_bytes(b"Description")
    (case / "verdict.yaml").write_bytes(b"\xff")
    monkeypatch.chdir(box.root)
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [v]} for v in (" a ", 1)]})
    fail = Mock(side_effect=AssertionError("review was called"))
    opts.update(include_side_effects=True, normalize=fail, compare=fail)
    monkeypatch.setattr(pipeline.cards, "select", fail)
    assert cli.main(["case", "c01", "--plan-only"], **opts) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["id"], report["old"], report["new"]) == (case.name, before, after)
    assert not {"score", "cards"} & report.keys()
    first, second = report["plans"]
    assert first["function"] == "clean"
    (probe,) = first["probes"]
    assert probe["args"] == [" a "]
    assert [x["stdout"].strip() for x in probe["result"]["old"]] == ['" a "'] * 2
    assert [x["stdout"].strip() for x in probe["result"]["new"]] == ['"a"'] * 2
    assert second["probes"][0]["result"]["new"][0]["exception"] == "AttributeError"
    assert box.worktrees().count(b"worktree ") == 1
    assert cli.main(["regression", "--case", "c01", "--plan-only"], **opts) == 0
    assert json.loads(capsys.readouterr().out) == {"cases": [report]}
    assert opts["provider"].call_count == 2
    fail.assert_not_called()


def test_cached_regression_matches_fresh_run_and_rejects_incomplete_data(
    box, offline, monkeypatch, capsys
):
    before = box.commit("def label(x): return x\n", "Before")
    after = box.commit("def label(x): return x.upper()\n", "After")
    root = box.root / "cases"
    case = root / "c01_demo"
    case.mkdir(parents=True)
    (case / "meta.yaml").write_text(
        f"repo: '{box.repo.as_posix()}'\nparent: {before}\ncommit: {after}\n", encoding="utf-8"
    )
    (case / "explanation.md").write_text("Description", encoding="utf-8")
    (case / "verdict.yaml").write_text("card_valid: no\nmismatches: []\n", encoding="utf-8")
    opts = offline(
        {"claims": []}, {"plans": [{"target": "t1", "args": [x]} for x in ["value", "A"]]}
    )
    args = ["regression", str(root), "--case", "c01", "--include-side-effects"]
    assert cli.main([*args, "--plan-only"], **opts) == 0
    report = json.loads(capsys.readouterr().out)
    assert cli.main(args, **opts) == 0
    fresh = json.loads(capsys.readouterr().out)
    assert fresh["totals"]["unlabelled"] == 0
    assert not fresh["cases"][0]["cards"]
    (candidate,) = fresh["cases"][0]["diagnostics"]["candidates"]
    assert candidate["kind"] == "side_effect"
    assert candidate["status"] == "低于出卡门槛"
    opts["provider"].assert_called()
    assert opts["provider"].call_count == 2
    cache = box.root / "observations.json"
    args += ["--from-plan", str(cache)]
    fail = Mock(side_effect=AssertionError("unexpected provider or script execution"))
    monkeypatch.setattr(pipeline, "audit", fail)
    monkeypatch.setattr(model, "_post", fail)
    monkeypatch.setattr(model, "local_settings", fail)
    cache.write_text(json.dumps(report), encoding="utf-8")
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == fresh
    for error, alter in [
        ("revisions", lambda r: r.update(new="another")),
        ("input", lambda r: r["plans"][0]["probes"][0].update(args=["different"])),
        ("Incomplete", lambda r: r["plans"][1].update(probes=[])),
        ("observations", lambda r: r["plans"][0]["probes"][0]["result"].update(stable=False)),
        ("repetition", lambda r: r["plans"][0]["probes"][0]["result"]["new"].pop()),
    ]:
        raw = json.loads(json.dumps(report))
        alter(raw["cases"][0])
        cache.write_text(json.dumps(raw), encoding="utf-8")
        assert cli.main(args) == 1
        assert error in capsys.readouterr().err
    fail.assert_not_called()
