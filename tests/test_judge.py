"""Reference matching must not depend on the order in which new probes were generated."""

from dataclasses import replace

from aftermess.judge import score
from aftermess.regression import CaseResult, Report
from aftermess.schema import Card, Finding, Label, Pair, Plan, Probe


def out(s):
    return dict(stdout=s, exception=None, message=None, timeout=False, exit_code=0)


def card(args, *, method="convert", name="p100.py", kind="side_effect", adapter="direct"):
    pair = Pair(name, [out("1")] * 2, [out("2")] * 2, True, "changed", False, "", "")
    call = Probe(Plan("a", adapter=adapter), args, {})
    return Card(Finding(kind, call, pair, None), "title", f"src/lib.py:{method}")


def reference(name="p03", source='convert("input")', kind="side_effect"):
    return Label(name, kind, source=source, old=out("1"), new=out("2"))


def test_position_is_never_enough_to_match_recorded_behavior():
    wrong = [
        card(["unrelated"], name="p03.py"),
        card(["input"], method="other"),
        card(["input"], kind="not_fixed"),
        card(["input", "extra"]),
    ]
    assert score(wrong, [reference()]).unlabelled == len(wrong)
    assert score(wrong, [reference()]).misses == ("p03",)
    assert score([card(["input"])], [replace(reference(), new=out("3"))]).matched == 0
    assert score([card(["input"])], [reference()]).hits == ({"probe": "p03", "card": "p100.py"},)


def test_no_duplicate_credit_and_weak_labels_do_not_change_strong_recall():
    strong = reference()
    weak = replace(reference("p04"), strength="weak")
    one = card(["input"])
    duplicate = card(["input"], name="p101.py")
    s = score([one, duplicate], [strong])
    assert (s.matched, s.missed, s.unlabelled) == (1, 0, 1)
    assert score([one], [weak, strong]).matched == 1
    weak_score = score([one], [weak])
    assert weak_score.matched == weak_score.missed == weak_score.unlabelled == 0
    assert weak_score.weak_hits == ({"probe": "p04", "card": "p100.py"},)
    miss = score([], [strong])
    rows = [
        CaseResult("a", [one, duplicate], s),
        CaseResult("b", [one], weak_score),
        CaseResult("c", [], miss),
        CaseResult("d", []),
    ]
    totals = Report(rows).as_dict()["totals"]
    assert (totals["hit_cases"], totals["positive_cases"], totals["scored_cases"]) == (1, 2, 3)
    assert totals["weak_hits"] == 1 and totals["recall"] == 0.5 and totals["precision"] == 1 / 3
    assert totals["max_false_per_case"] == 1


def test_sequence_requires_the_same_order_counts_and_selector():
    src = """\
for i in range(3):
    processor.convert("first", "name -a")
processor.convert("first", "name -b")
"""
    label = reference(source=src)
    a, b = {"args": ["first", "name -a"], "repeat": 3}, {"args": ["first", "name -b"]}

    def review(seq):
        return score([card(seq, adapter="sequence")], [label]).matched

    assert review([a, b])
    assert not review([{**a, "repeat": 2}, b])
    assert not review([b, a])
    assert not review([{**a, "args": ["first", "name -b"]}, {"args": ["first", "name -a"]}])
    assert not review([a, {"args": ["second", "name -b"]}])


def test_matching_respects_length_depth_and_literals_without_executing_source(tmp_path):
    marker = tmp_path / "unsafe"
    label = reference(source=f'open({str(marker)!r}, "w")\nconvert("q"*19)')
    assert score([card(["x" * 19])], [label]).matched == 1
    assert score([card(["x" * 20])], [label]).matched == 0
    assert not marker.exists()
    src = "path=" + repr("a" + "\\" * 4 + "b") + "\nconvert(path)"
    assert score([card(["a" + "\\" * 2 + "b"])], [reference(source=src)]).matched == 0


def test_explicit_reference_names_are_supported_without_sequential_id_inference():
    label = Label("p04", "side_effect")
    assert score([card([], name="p04.py")], [label]).matched == 1
    assert score([card([], name="p004.py")], [label]).matched == 0
    partial = replace(label, source="convert()")
    assert score([card([], name="p04.py")], [partial]).matched == 0


def test_reference_checks_receiver_and_constructor_shape_for_the_same_method():
    label = reference(source='client = Box(storage)\nclient.read("key")')
    sample = card(["key"], method="Box.read")

    def match(method="Box.read", **receiver):
        plan = replace(sample.finding.probe.plan, receiver=receiver)
        probe = replace(sample.finding.probe, plan=plan)
        current = replace(sample, function=method, finding=replace(sample.finding, probe=probe))
        return score([current], [label]).matched

    assert match(args=[{}])
    assert not match(method="Other.read", args=[{}])
    assert not match(args=[{}, "another"])
    assert not match(kwargs={"storage": {}})
    assert not match(attrs={})


def test_reference_reads_literal_values_at_the_call_site_and_never_runs_context_managers():
    label = reference(
        source="""\
with inaccessible_service() as handle:
    values = [{"key": "inside"}]
    handle.convert(values)
values = [{"key": "outside"}]
"""
    )
    assert score([card([[{"key": "inside"}]])], [label]).matched == 1
    assert score([card([[{"key": "outside"}]])], [label]).matched == 0


def test_reference_resolves_local_helpers_per_call_without_traversing_unused_definitions():
    src = """\
def unrelated():
    api.convert("unused")
def read(entry, factory):
    api = source.Record.__new__(source.Record)
    item = {"entry": entry}
    api.convert(item)
print(read("first", absent), read(entry="second", factory=other))
"""
    first, second = [{"args": [{"entry": k}]} for k in ("first", "second")]

    def review(items):
        actual = card(items, adapter="sequence", method="Record.convert")
        return score([actual], [reference(source=src)]).matched

    assert review([first, second])
    assert not review([second, first])
    assert not review([first])
