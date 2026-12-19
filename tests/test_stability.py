"""Stable observations from noisy repeats, using data only."""

import json

import pytest

from aftermess import cards, pipeline, runner
from aftermess.compare import failed_entry
from aftermess.normalize import normalize, value
from aftermess.schema import Check, Claim, Pair, Plan, Probe


def observation(data):
    return dict(stdout=json.dumps(data), message=None, exception=None, exit_code=0, timeout=False)


def samples(old, new, name="sample"):
    return Pair(
        name,
        python_executable="",
        python_version="",
        **runner.summarize(list(map(observation, old)), list(map(observation, new))),
    )


def test_only_the_unstable_leaves_are_hidden_on_both_sides():
    left = [
        {"metrics": {"sample": i, "size": 4}, "data": [{"id": 1, "tag": "red"}]} for i in (1, 2)
    ]
    right = [
        {"metrics": {"sample": 9, "size": 6}, "data": [{"id": i, "tag": "blue"}]} for i in (1, 2)
    ]
    pair = samples(left, right)
    normalized = normalize(pair, None)
    assert not pair.stable and normalized.stable and normalized.observed == "changed"
    assert value(normalized.old[0]["stdout"]) == {"metrics": {"size": 4}, "data": [{"tag": "red"}]}
    assert value(normalized.new[1]["stdout"]) == {"metrics": {"size": 6}, "data": [{"tag": "blue"}]}
    assert normalized.reasons == ("屏蔽不稳定字段 $.data[0].id", "屏蔽不稳定字段 $.metrics.sample")
    assert normalized.original == pair and value(pair.old[1]["stdout"]) == left[1]


def test_failure_response_can_coexist_with_noise_and_is_reproducible():
    left = [{"status": 200, "result": {"extra": i, "value": "yes"}} for i in (11, 12)]
    right = [{"status": 503, "result": "busy"}] * 2
    probe = Probe(Plan("x", adapter="http"), [{"method": "GET", "path": "/sample"}], {})
    log = pipeline.Diagnostics()
    (card,) = pipeline.review(
        [probe],
        [samples(left, right)],
        {"x": "service.py:view"},
        [],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    record = cards.as_dict(card)
    assert not log.unstable and log.normalization[0]["reasons"] == record["normalization"]
    assert value(record["old"]["stdout"]) == {"status": 200, "result": {"value": "yes"}}
    assert value(record["raw"]["old"]["stdout"]) == left[0]
    assert failed_entry(value(record["new"]["stdout"]), "http")


def test_missing_keys_are_masked_across_the_batch_without_hiding_other_edits():
    pair = samples([{"fixed": 1}, {"fixed": 1, "optional": 1}], [{"fixed": 1, "optional": 3}] * 2)
    clean = normalize(pair, None)
    assert clean.observed == "unchanged" and clean.old == clean.new
    assert clean.masked_paths == (("optional",),)


def test_heterogeneous_rows_and_sequence_length_changes_do_not_shift_indices():
    pair = samples(
        [{"v": [1, 2], "s": "a"}, {"v": [0, 1, 2], "s": "a"}], [{"v": [1, 2], "s": "b"}] * 2
    )
    clean = normalize(pair, None)
    assert value(clean.old[0]["stdout"]) == {"s": "a"}
    assert value(clean.new[0]["stdout"]) == {"s": "b"}


@pytest.mark.parametrize(
    "left,right",
    [
        ([1, 2], [1, 2]),
        (["ok", "fail"], ["done", "done"]),
        ([{"counter": 1}, {"counter": 2}], [{"counter": 1}] * 2),
        ([[1, 2], [2, 1]], [[1, 2]] * 2),
    ],
)
def test_no_comparable_field_remains_unstable(left, right):
    log = pipeline.Diagnostics()
    item = Probe(Plan("f"), [], {})
    assert not pipeline.review(
        [item],
        [samples(left, right)],
        {"f": "m.py:f"},
        [],
        (),
        diagnostics=log,
        include_side_effects=True,
    )
    assert len(log.unstable) == 1 and not log.candidates


def test_changing_runtime_metadata_may_be_the_only_difference_between_runs():
    old = ["<Widget object at 0x1122>", "<Widget object at 0x1234>"]
    new = ["<Widget object at 0x5678>", "<Widget object at 0x9abc>"]
    clean = normalize(samples(old, new), None)
    assert clean.stable and clean.observed == "unchanged" and clean.reasons == ("内存地址",)


def test_no_recovery_on_timeout_or_program_failure():
    pair = samples([{"key": "x", "nonce": i} for i in (1, 2)], [{"key": "z"}] * 2)
    pair.old[0]["timeout"] = True
    assert not normalize(pair, None)
    pair.old[0].update(timeout=False, exception="ValueError", exit_code=1)
    assert not normalize(pair, None)


def test_a_stable_exception_on_one_side_is_preserved_across_field_masking():
    pair = samples([{"item": 2, "time": i} for i in (3, 4)], ["", ""])
    for item in pair.new:
        item.update(stdout="", exit_code=1, exception="ValueError", message="invalid")
    clean = normalize(pair, None)
    assert clean.stable and clean.new == pair.new
    assert value(clean.old[0]["stdout"]) == {"item": 2}


def test_a_missing_target_is_still_unavailable_after_address_removal():
    pair = samples(["", ""], ["<Widget object at 0x0023>", "<Widget object at 0xabcd>"])
    for item in pair.old:
        item.update(
            stdout="",
            exit_code=1,
            exception="ImportError",
            message="Target unavailable in this revision",
        )
    notes = []
    assert not normalize(pair, None, reasons=notes)
    assert notes == ["旧版没有该函数"]


def test_masked_check_is_not_counted_even_with_an_independent_control():
    c = Claim("k", "All records include a revision.", "fix", "t", "items", "fields")
    plan = Plan("t", claim_id="k", check=Check("contains", "revision"))
    data = samples([{"n": 0}] * 2, [{"n": 1, "revision": i} for i in (7, 8)])
    control = samples([{"n": 0}] * 2, [{"n": 1, "revision": 2}] * 2, "control")
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [Probe(plan, [x], {}) for x in ("row", "other")],
        [data, control],
        {"t": "m.py:show"},
        [c],
        (),
        diagnostics=log,
    )
    assert "屏蔽" in log.candidates[0]["support"]


def test_masked_values_are_not_positive_controls_for_other_rows():
    c = Claim("k", "No secret in replies.", "fix", "t", "items", "no secrets")
    plan = Plan("t", claim_id="k", check=Check("not_contains", "secret"))
    pair = samples([{"v": "secret"}] * 2, [{"v": "secret"}] * 2)
    control = samples(
        [{"v": "secret"}] * 2, [{"v": "", "extra": i} for i in ("secret", "visible")], "control"
    )
    log = pipeline.Diagnostics()
    assert not pipeline.review(
        [Probe(plan, [x], {}) for x in ("row", "other")],
        [pair, control],
        {"t": "m.py:show"},
        [c],
        (),
        diagnostics=log,
    )
    assert "独立成功对照" in log.candidates[0]["support"]
