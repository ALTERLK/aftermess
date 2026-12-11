import json
from unittest.mock import Mock

import pytest
import yaml

from aftermess import __main__ as cli
from aftermess import pipeline, regression
from aftermess.schema import Label, Score


def make_case(root, i):
    folder = root / f"c{i:02d}_repo_sample"
    folder.mkdir()
    (folder / "meta.yaml").write_text(
        "repo: local\nparent: before\ncommit: after\n", encoding="utf-8"
    )
    (folder / "explanation.md").write_bytes(b"promise\r\nline two")
    (folder / "verdict.yaml").write_text(
        "card_valid: yes\nmismatches:\n  - probe: p03b\n    kind: wrong_reason\n    note: 'private'\n",
        encoding="utf-8",
    )
    for name in ("predictions.yaml", "actual.json", "baseline.txt"):
        (folder / name).write_bytes(b"\xffprivate-data")
    return folder


def test_evaluate_all_cases_without_label_leakage(tmp_path, monkeypatch):
    cases = [make_case(tmp_path, i) for i in range(1, 17)]
    audit = Mock(return_value=[])
    monkeypatch.setattr(regression.pipeline, "audit", audit)
    report = regression.evaluate(tmp_path)
    results = report.as_dict()
    assert [c["id"] for c in results["cases"]] == [c.name for c in cases]
    assert all(not c["cards"] and c["score"]["missed"] == 1 for c in results["cases"])
    assert results["totals"]["missed"] == 16
    assert results["totals"]["precision"] is None
    assert "private" not in str(results)
    assert audit.call_count == 16
    for c, call in zip(cases, audit.call_args_list, strict=True):
        assert call.args == (c / "local", "before", "after", "promise\r\nline two")
        assert set(call.kwargs) == {"diagnostics"}
        assert not call.kwargs["diagnostics"].as_dict()


def test_score_hook_receives_only_labels_after_selection(tmp_path, monkeypatch):
    case = make_case(tmp_path, 5)
    audit = Mock(return_value=[])
    monkeypatch.setattr(regression.pipeline, "audit", audit)
    score = Mock(return_value=Score(0, 1, 0))
    monkeypatch.setattr(regression.judge, "score", score)
    row = regression.evaluate(tmp_path, case_ids=["c05"]).as_dict()["cases"][0]
    assert (row["score"]["matched"], row["score"]["missed"], row["score"]["unlabelled"]) == (
        0,
        1,
        0,
    )
    score.assert_called_once_with([], [Label("p03b", "wrong_reason", note="private")])
    for data in [None, {"card_valid": None, "mismatches": [{"probe": None}]}]:
        (case / "verdict.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
        assert regression.run_case(case).score is None
    assert score.call_count == 1


def test_missing_or_ambiguous_case_fails_before_first_request(tmp_path, monkeypatch):
    case = make_case(tmp_path, 5)
    audit = Mock()
    monkeypatch.setattr(regression.pipeline, "audit", audit)
    with pytest.raises(ValueError, match="c13"):
        regression.evaluate(tmp_path, case_ids=["c05", "c13"])
    (tmp_path / "c05_second").mkdir()
    with pytest.raises(ValueError, match="found 2"):
        regression.evaluate(tmp_path, case_ids=["c05"])
    audit.assert_not_called()
    assert case.exists()


def test_exclusions_are_listed_and_never_enter_the_label_denominator(tmp_path, monkeypatch):
    folders = [make_case(tmp_path, i) for i in range(1, 4)]
    for folder in folders[:2]:
        (folder / "verdict.yaml").write_bytes(b"\xff")
    results = iter(
        [("无法评估", "导入失败 | 缺少依赖"), ("超出范围", "没有目标"), ("已检查无卡", "")]
    )

    def audit(*args, diagnostics):
        diagnostics.status, diagnostics.reason = next(results)
        diagnostics.comparable_count = int(not diagnostics.reason)
        return []

    monkeypatch.setattr(pipeline, "audit", audit)
    report = regression.evaluate(tmp_path, case_ids=[folder.name for folder in folders])
    data = report.as_dict()
    assert [r["status"] for r in data["cases"]] == ["无法评估", "超出范围", "已检查无卡"]
    assert [r["id"] for r in data["excluded_cases"]] == [d.name for d in folders[:2]]
    assert all("score" not in r for r in data["cases"][:2])
    assert data["totals"]["scored_cases"] == data["totals"]["missed"] == 1
    assert data["totals"]["recall"] == 0
    text = report.markdown()
    for case in data["cases"]:
        assert f"| {case['id']} | {case['status']} |" in text
    assert r"导入失败 \| 缺少依赖" in text
    assert "强卡召回 0 / 1" in text


def test_replaying_preflight_exclusions_keeps_reasons_offline(tmp_path, monkeypatch, capsys):
    cases = [make_case(tmp_path, i) for i in (1, 2)]
    plans = []
    for case, status, why in zip(
        cases, ("无法评估", "超出范围"), ("导入超时", "没有目标"), strict=True
    ):
        plan = pipeline.PlanReport("before", "after", [], (), [], status=status, reason=why)
        plans.append({"id": case.name, **plan.as_dict()})
    saved = tmp_path / "saved.json"
    saved.write_text(json.dumps({"cases": plans}), encoding="utf8")
    dest = tmp_path / "review" / "REPORT.md"
    blocked = Mock(side_effect=AssertionError("Unexpected execution"))
    monkeypatch.setattr(pipeline.runner, "preflight", blocked)
    monkeypatch.setattr(pipeline.model, "request_json", blocked)
    args = [
        "regression",
        str(tmp_path),
        "--case",
        cases[0].name,
        "--case",
        cases[1].name,
        "--from-plan",
        str(saved),
        "--report",
        str(dest),
    ]
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["totals"]["scored_cases"] == 0
    assert report["totals"]["recall"] is None
    assert [c["reason"] for c in report["excluded_cases"]] == ["导入超时", "没有目标"]
    assert "无法评估 | 导入超时" in dest.read_text(encoding="utf8")
    blocked.assert_not_called()


def test_no_function_change_is_outside_scope_but_failures_are_inconclusive(box, offline):
    options = offline()
    log = pipeline.Diagnostics()
    assert pipeline.audit(box.repo, box.parent, box.sha, "Notes.", diagnostics=log, **options) == []
    assert log.status == "超出范围" and "函数" in log.reason
    options["provider"].assert_not_called()
    for stage, why in [("signature", "签名无法绑定"), ("render", "探测未生成")]:
        log = pipeline.Diagnostics(issues=[{"stage": stage}])
        assert pipeline.review([], [], {}, [], (), diagnostics=log) == []
        assert log.status == "无法评估" and why in log.reason
