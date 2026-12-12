import math
from dataclasses import replace

from aftermess import boundaries, context, generate, pipeline
from aftermess.schema import Plan


def test_field_only_change_never_calls_provider_and_runs_constructor(box, offline):
    text = """\
def option(**rules):
    return rules

class Packet:
    payload: str = option(max_length=4)
    def __init__(self, payload, flag=False):
        if len(payload)>self.payload["max_length"]:
            raise ValueError("length")
        self.n = len(payload)
    def __repr__(self):
        return str(self.n)
"""
    a = box.commit(text, "Original")
    b = box.commit(text.replace("max_length=4", "max_length=8"), "Longer payload")
    options = offline()
    report = pipeline.audit(
        box.repo, a, b, "Accept longer text.", plan_only=True, include_side_effects=True, **options
    )
    options["provider"].assert_not_called()
    assert [len(p["kwargs"]["payload"]) for p in report.plans] == [8, 9, 18]
    assert all(
        p["function"] == "Packet" and p["origin"].startswith("boundary:") for p in report.plans
    )
    at, above, far = [p["probes"][0]["result"] for p in report.plans]
    assert at["old"][0]["exception"] == "ValueError" and at["new"][0]["stdout"].strip() == '"8"'
    assert above["observed"] == far["observed"] == "error"


def test_bounds_are_linked_to_changed_expressions_and_seed_shape(box):
    a = box.commit("def check(label, values, *, ratio):\n    return len(label) <= 3\n", "Before")
    b = box.commit(
        """\
LIMIT = 7
NOISE = 999
def check(label, values, *, ratio):
    other = 111
    if len(values) > LIMIT:
        raise ValueError
    if not -0.5 <= ratio <= 1.5:
        raise ValueError
    return len(label) <= 3
""",
        "After",
    )
    ctx = context.collect(box.repo, a, b)
    (t,) = ctx.targets
    base = Plan(t.id, args=["abc", [5, 6]], kwargs={"ratio": 0.2})
    rows = list(boundaries.plans(ctx, [base]))
    assert len(rows) == 9
    assert [len(p.args[1]) for p in rows[:3]] == [7, 8, 17]
    assert all(p.args[0] == "abc" and 999 not in p.args for p in rows)
    assert rows[1].kwargs == {"ratio": 0.2}
    assert rows[3].args == base.args == ["abc", [5, 6]]
    assert [p.kwargs["ratio"] for p in rows[3:]] == [
        -0.5,
        math.nextafter(-0.5, -math.inf),
        -10.5,
        1.5,
        math.nextafter(1.5, math.inf),
        11.5,
    ]


def test_module_constant_edit_and_slice_match_unchanged_functions(box, offline):
    before = "CAPACITY = 30\n\ndef crop(data:str):\n    return data[:CAPACITY]\n"
    a = box.commit(before, "Before")
    b = box.commit(before.replace("30", "12"), "After")
    ctx = context.collect(box.repo, a, b)
    opts = offline()
    rows = generate.plan([], ctx, include_side_effects=True, **opts)
    assert [len(p.args[0]) for p in rows] == [12, 13, 24]
    assert all(p.claim_id is None for p in rows)
    opts["provider"].assert_not_called()


def test_omitted_positional_only_limit_preserves_literal_defaults(box):
    text = """\
def accept(prefix="ok", quantity=1, /):
    return quantity <= 4
def unknown(prefix=lookup(), quantity=1, /):
    return quantity <= 4
"""
    old = box.commit(text, "Old bound")
    new = box.commit(text.replace("<= 4", "<= 5"), "New bound")
    ctx = context.collect(box.repo, old, new)
    first, second = ctx.targets
    rows = list(boundaries.plans(ctx, []))
    assert [p.args for p in rows] == [["ok", 5], ["ok", 6], ["ok", 15]]
    assert all(p.target == first.id and p.kwargs == {} for p in rows)
    seed = Plan(second.id, args=["provided"])
    supplied = [p for p in boundaries.plans(ctx, [seed]) if p.target == second.id]
    assert [p.args for p in supplied] == [["provided", 5], ["provided", 6], ["provided", 15]]
    assert seed.args == ["provided"]


def test_large_and_unrelated_constants_are_not_allocated(box):
    text = """\
def limit(x, y):
    timeout = 501
    if len(y) > 9999999999:
        return False
    return 8 >= x
"""
    ctx = context.collect(box.repo, box.sha, box.commit(text, "New check"))
    assert [(b.parameter, b.limit, b.direction) for b in ctx.boundaries] == [("x", 8, 1)]
    assert [p.args[0] for p in boundaries.plans(ctx, [])] == [8, 9, 18]
    b = replace(ctx.boundaries[0], parameter="y", length=True, limit=4096)
    assert not list(boundaries.plans(replace(ctx, boundaries=(b,)), [Plan("t1", args=[0, [3]])]))
