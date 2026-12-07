from unittest.mock import Mock

import pytest
import yaml

from aftermess import regression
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
