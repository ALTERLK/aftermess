import pytest
import yaml


@pytest.mark.parametrize("empty", [None, "", "[]\n"])
def test_refuse_empty_before_execution(prepared, empty):
    b = prepared
    b.probes({"probe.py": "raise AssertionError"})
    if empty is not None:
        (b.case / "predictions.yaml").write_text(empty, encoding="utf-8")
    for command in ("lock_predictions", "run_probes"):
        assert "先写预测" in b.tool(command, b.case, ok=False).stderr
    assert not (b.case / "predictions.lock").exists()
    assert not (b.root / ".worktrees").exists()


def test_missing_and_altered_lock(single):
    b = single
    assert "predictions.lock" in b.tool("run_probes", b.case, ok=False).stderr
    b.tool("lock_predictions", b.case)
    path = b.case / "predictions.yaml"
    path.write_bytes(path.read_bytes() + b"\n")
    assert "哈希不匹配" in b.tool("run_probes", b.case, ok=False).stderr
    assert not (b.case / "actual.json").exists()
    assert not (b.case / "baseline.txt").exists()
    assert not (b.root / ".worktrees").exists()


def test_coverage_and_validity(single):
    b = single
    path = b.case / "predictions.yaml"
    rows = yaml.safe_load(path.read_bytes())
    for invalid in (rows * 2, [dict(rows[0], confidence=True)], [dict(rows[0], expected="")]):
        path.write_text(yaml.safe_dump(invalid), encoding="utf-8")
        assert "先写预测" in b.tool("lock_predictions", b.case, ok=False).stderr
    b.sheet()
    b.tool("lock_predictions", b.case)
    b.probes({"extra.py": "print(1)"})
    assert "extra.py" in b.tool("run_probes", b.case, ok=False).stderr
    assert not (b.root / ".worktrees").exists()
