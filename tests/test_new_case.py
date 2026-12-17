import yaml


def test_blank_templates_and_exact_git_data(prepared):
    b = prepared
    case = b.case
    assert yaml.safe_load((case / "meta.yaml").read_bytes()) == {
        "repo": str(b.repo),
        "commit": b.sha,
        "parent": b.parent,
        "files": ["sample.py"],
    }
    assert (case / "diff.patch").read_bytes() == b.git("diff", f"{b.parent}..{b.sha}")
    assert (case / "explanation.md").read_bytes() == b.git("log", "-1", "--format=format:%B")
    assert not list((case / "probes").iterdir())
    sheet = yaml.safe_load((case / "predictions.yaml").read_bytes())
    assert sheet == [dict.fromkeys(("probe", "expected", "confidence", "note"))]
    verdict = yaml.safe_load((case / "verdict.yaml").read_bytes())
    assert verdict.pop("mismatches") == [
        dict.fromkeys(
            (
                "probe",
                "kind",
                "deterministic",
                "i_knew_before",
                "would_act",
                "predict_right_with_diff",
                "note",
            )
        )
    ]
    assert verdict == dict.fromkeys(("card_valid", "baseline_shows_it", "baseline_diff_count"))


def test_no_overwrite_no_traversal_no_root_commit(prepared):
    b = prepared
    explanation = b.case / "explanation.md"
    explanation.write_bytes(b"keep")
    b.tool("new_case", b.repo, b.sha, "sample", ok=False)
    assert explanation.read_bytes() == b"keep"
    b.tool("new_case", b.repo, b.sha, "../outside", ok=False)
    assert not (b.validation / "outside").exists()
    b.tool("new_case", b.repo, b.parent, "root", ok=False)
    assert not (b.validation / "cases" / "root").exists()
