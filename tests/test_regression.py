import json
from dataclasses import asdict
from unittest.mock import Mock

import pytest
import yaml

from aftermess import __main__ as cli
from aftermess import pipeline, regression, runner
from aftermess.schema import Label, Pair, Plan, Score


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
    report = regression.evaluate(tmp_path, include_side_effects=True)
    results = report.as_dict()
    assert [c["id"] for c in results["cases"]] == [c.name for c in cases]
    assert all(not c["cards"] and c["score"]["missed"] == 1 for c in results["cases"])
    assert results["totals"]["missed"] == 16
    assert results["totals"]["precision"] is None
    assert "private" not in str(results)
    assert audit.call_count == 16
    for c, call in zip(cases, audit.call_args_list, strict=True):
        assert call.args == (c / "local", "before", "after", "promise\r\nline two")
        assert set(call.kwargs) == {"diagnostics", "include_side_effects"}
        assert call.kwargs["include_side_effects"] is True
        assert not call.kwargs["diagnostics"].as_dict()


def test_score_hook_receives_only_labels_after_selection(tmp_path, monkeypatch):
    case = make_case(tmp_path, 5)
    audit = Mock(return_value=[])
    monkeypatch.setattr(regression.pipeline, "audit", audit)
    score = Mock(return_value=Score(0, 1, 0))
    monkeypatch.setattr(regression.judge, "score", score)
    report = regression.evaluate(tmp_path, case_ids=[case.name], include_side_effects=True)
    row = report.as_dict()["cases"][0]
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

    def audit(*args, diagnostics, include_side_effects):
        assert include_side_effects
        diagnostics.status, diagnostics.reason = next(results)
        diagnostics.comparable_count = int(not diagnostics.reason)
        return []

    monkeypatch.setattr(pipeline, "audit", audit)
    report = regression.evaluate(
        tmp_path, case_ids=[folder.name for folder in folders], include_side_effects=True
    )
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
        assert pipeline.review([], [], {}, [], (), diagnostics=log, include_side_effects=True) == []
        assert log.status == "未覆盖" and why in log.reason


def test_only_uniform_environment_failures_leave_the_recall_denominator(tmp_path):
    def observed(kind=None, message=None):
        return dict(
            stdout="", exception=kind, message=message, exit_code=int(bool(kind)), timeout=False
        )

    def record(index, old, new):
        pair = Pair(
            f"p{index:03d}.py",
            python_executable="local",
            python_version="3.12",
            **runner.summarize([old] * 2, [new] * 2),
        )
        seed = Plan("t", args=[index])
        return {
            **asdict(seed),
            "file": "example.py",
            "function": "read",
            "probes": [dict(args=seed.args, kwargs={}, mutation=None, result=asdict(pair))],
        }

    absent = observed("ImportError", "Target unavailable in this revision")
    dependency = observed("ModuleNotFoundError", "No module named 'optional_dependency'")
    config = observed("MissingCredentialError", "missing")
    cases = [
        ([(absent, observed()), (absent, observed())], "未覆盖", "旧版没有该函数"),
        ([(dependency, dependency)] * 2, "无法评估", "导入失败"),
        ([(dependency, dependency), (config, config)], "未覆盖", "缺少配置"),
        ([(dependency, dependency), (absent, observed())], "未覆盖", "旧版没有该函数"),
        ([(absent, dependency)], "未覆盖", "旧版没有该函数"),
    ]
    rows = []
    for i, (pairs, status, _) in enumerate(cases, 1):
        folder = make_case(tmp_path, i)
        if status == "无法评估":
            (folder / "verdict.yaml").write_bytes(b"invalid: [")
        rows.append(
            {
                "id": folder.name,
                "old": "before",
                "new": "after",
                "claims": [],
                "announced_fields": [],
                "issues": [],
                "plans": [record(n, *pair) for n, pair in enumerate(pairs, 1)],
            }
        )
    saved = tmp_path / "plans.json"
    saved.write_text(json.dumps({"cases": rows}), encoding="utf-8")
    report = regression.evaluate(
        tmp_path, case_ids=[r["id"] for r in rows], from_plan=saved, include_side_effects=True
    )
    data = report.as_dict()
    text = report.markdown()
    for row, (_, status, reason) in zip(data["cases"], cases, strict=True):
        assert row["status"] == status and reason in row["reason"]
        assert f"| {row['id']} | {status} |" in text
        if status == "未覆盖":
            assert row["score"]["missed"] == 1
        else:
            assert "score" not in row
    assert [r["id"] for r in data["excluded_cases"]] == [rows[1]["id"]]
    assert data["totals"]["scored_cases"] == data["totals"]["missed"] == 4
    assert data["totals"]["recall"] == 0
    assert "未覆盖的案例计入召回分母" in text and "强卡召回 0 / 4" in text


def test_unexecuted_attempts_do_not_override_a_shared_environment_failure():
    log = pipeline.Diagnostics(
        issues=[{"stage": "signature"}, {"stage": "render"}],
        unevaluable=[{"reason": "无法评估：缺少配置"}],
    )
    log.finish([], 0)
    assert log.status == "无法评估"
    assert "签名无法绑定" in log.reason and "探测未生成" in log.reason
    empty = pipeline.Diagnostics()
    empty.finish([], 0)
    assert empty.status == "未覆盖" and empty.reason
