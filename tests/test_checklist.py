"""Checklist ordering and rendering from executed review rows."""

import json

from aftermess import checklist
from aftermess.__main__ import main


def run(status, message="", exception=None):
    return {"status": status, "message": message, "exception": exception, "tail": "", "timeout": False}


def row(ident, quote, old, new, kind="core", reason=""):
    return {
        "hypothesis": {
            "id": ident,
            "quote": quote,
            "kind": kind,
            "scenario": f"scenario {ident}",
            "expected": f"expected {ident}",
        },
        "test": {"path": f"tests/test_aftermess_{ident}.py", "name": f"test_{ident}", "source": "x = 1\n"},
        "target": "pkg/mod.py:f",
        "old": old,
        "new": new,
        "stable": True,
        "reason": reason,
    }


FAIL_A = run("failed", "assert 1 == 2", "AssertionError")
FAIL_B = run("failed", "assert 3 == 2", "AssertionError")


def result(rows):
    return {"old": "a" * 40, "new": "b" * 40, "status": "有卡", "diagnostics": {"tests": rows}}


def test_groups_and_strength_order():
    rows = [
        row("p001", "Claim one.", FAIL_A, FAIL_A),  # unchanged and still wrong
        row("p002", "Claim one.", FAIL_A, run("passed")),  # fixed as claimed
        row("p003", "Claim two.", run("passed"), FAIL_B),  # broke what used to work
        row("p004", "Claim two.", FAIL_A, FAIL_B),  # changed but still wrong
        row("p005", "Claim three.", run("passed"), run("passed")),
        row("p006", "Claim three.", FAIL_A, FAIL_B, reason="测试自身问题"),
    ]
    built = checklist.build(result(rows), top=3)
    assert [i["id"] for i in built["top"]] == ["p003", "p001", "p004"]
    assert built["top"][0]["strength"] == "改动后不再成立"
    assert built["counts"] == {"与说法不符": 3, "按说法生效": 1, "两版都符合": 1, "未采用": 1}
    assert [t["id"] for t in built["regression_tests"]] == ["p002"]
    assert built["top"][0]["reproduce"]["new"] == {
        "revision": "b" * 40,
        "command": "python -m pytest 'tests/test_aftermess_p003.py::test_p003'",
    }


def test_one_claim_cannot_fill_the_top():
    rows = [row(f"p00{n}", "Same claim.", run("passed"), FAIL_B) for n in range(1, 4)]
    rows.append(row("p004", "Other claim.", run("passed"), FAIL_B))
    built = checklist.build(result(rows), top=2)
    assert [i["claim"] for i in built["top"]] == ["Same claim.", "Other claim."]
    assert len(built["more"]) == 2


def test_render_never_calls_a_change_wrong():
    text = checklist.render(checklist.build(result([row("p001", "Claim.", FAIL_A, FAIL_B)])))
    assert "说明原句：Claim." in text and "这不是错误判定" in text
    assert "bug" not in text.lower() and "没修好" not in text
    empty = checklist.render(checklist.build(result([])))
    assert "没有发现与说明不符的场景" in empty


def test_write_tests_and_cli(tmp_path, capsys):
    data = result([row("p001", "Claim.", run("passed"), FAIL_B), row("p002", "Claim.", FAIL_A, run("passed"))])
    path = tmp_path / "result.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(["checklist", str(path), "--write-tests", str(tmp_path / "out"), "--include-regression"]) == 0
    assert "改动后不再成立" in capsys.readouterr().out
    assert sorted(p.name for p in (tmp_path / "out" / "tests").iterdir()) == [
        "test_aftermess_p001.py",
        "test_aftermess_p002.py",
    ]
    assert main(["checklist", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["与说法不符"] == 1


def test_second_item_of_a_claim_waits_for_other_claims():
    rows = [
        row("p001", "Cut claim.", FAIL_A, FAIL_A),  # head-on check, unchanged
        row("p002", "Cut claim.", FAIL_A, FAIL_A),  # another head-on check of the same sentence
        row("p003", "Collapse claim.", FAIL_A, FAIL_B, kind="gap"),  # variant of another sentence
    ]
    assert [i["id"] for i in checklist.build(result(rows), top=2)["top"]] == ["p001", "p003"]


def test_head_on_check_before_variants():
    rows = [
        row("p001", "Claim one.", FAIL_A, FAIL_B, kind="gap"),  # variant changed, still wrong
        row("p002", "Claim two.", FAIL_A, FAIL_A),  # head-on check, nothing changed
        row("p003", "Claim one.", FAIL_A, FAIL_A, kind="gap"),
    ]
    assert [i["id"] for i in checklist.build(result(rows), top=3)["top"]] == ["p002", "p001", "p003"]


def test_summary_keeps_first_line():
    multi = run("failed", "assert 'a-' == 'a'\n  \n  - a\n  + a-", "AssertionError")
    rows = [row("p001", "Claim.", FAIL_A, multi)]
    assert checklist.build(result(rows))["top"][0]["new"] == "失败：assert 'a-' == 'a'"
