import json
from unittest.mock import Mock

from aftermess import __main__ as cli
from aftermess import pipeline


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
    assert json.loads(capsys.readouterr().out) == {"cards": []}
    audit.assert_called_once_with(
        tmp_path, "a", "b", "an explanation", python="other", cache_dir=tmp_path
    )


def test_case_directory_id_and_regression_with_cached_fake_model(
    monkeypatch, capsys, tmp_path, offline, review_context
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
    monkeypatch.setattr(pipeline.context, "collect", lambda *a: review_context)
    from aftermess.schema import Pair

    monkeypatch.setattr(
        pipeline.runner,
        "run_pair",
        lambda *a, **kw: [
            Pair(f"p{i:03d}.py", [], [], True, "unchanged", False, "", "") for i in [1, 2]
        ],
    )
    opts = offline({"claims": []}, {"plans": [{"target": "t1", "args": [x]} for x in ["x", "y"]]})
    opts.update(normalize=lambda p, c, **kw: p, compare=lambda *args: None)
    for spec in ("c05", str(dirs[4])):
        assert cli.main(["case", spec], **opts) == 0
        assert json.loads(capsys.readouterr().out) == {"id": dirs[4].name, "cards": []}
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
