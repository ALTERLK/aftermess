"""Validate actual call expressions without importing the target package."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from aftermess import adapters, context, pipeline, recordings, runner, signatures
from aftermess.schema import Context, Definition, Entry, Pair, Plan, Probe, Resource, Target


def definition(code):
    return Definition("module.py", 1, "ignored", code)


def prepare(context, plan):
    return adapters.prepare(Probe(plan, plan.args, plan.kwargs), context)[0]


def signature(params):
    return signatures.signature(definition(f"def f({params}): pass"), False)


@pytest.mark.parametrize(
    "params,args,kwargs,corrected",
    [
        ("x, /, *, n", [], {"x": 1, "n": 2}, ([1], {"n": 2})),
        ("x, *, n", [1, 2], {}, ([1], {"n": 2})),
        ("x, *, debug=False, n", [1, 2], {}, ([1], {"n": 2})),
        ("*, use_cache", [], {"useCache": True}, ([], {"use_cache": True})),
        ("x, *values, **named", [1, 2, 3], {"name": "a"}, ([1, 2, 3], {"name": "a"})),
        ("x=compute()", [], {}, ([], {})),
        ("x=1, /, **kwargs", [], {"x": 4}, ([], {"x": 4})),
        ("x=1, y=2, /", [], {"x": 4, "y": 3}, ([4, 3], {})),
    ],
)
def test_argument_placement_and_defaults_are_data_only(params, args, kwargs, corrected):
    result = signatures.bind([signature(params)], args, kwargs)
    assert result[:2] == corrected


@pytest.mark.parametrize(
    "params,args,kwargs",
    [
        ("x, *, y", ["first"], {}),
        ("x, y", [1, 2, 3], {}),
        ("x", [1], {"x": 1}),
        ("a, *, b=1, c=2", [1, 2], {}),
        ("start", [], {"unrelated": 1}),
        ("x=1,y=2,/", [], {"y": 3}),
    ],
)
def test_no_imaginary_missing_values_or_dropped_arguments(params, args, kwargs):
    with pytest.raises(signatures.Rejected):
        signatures.bind([signature(params)], args, kwargs)


def test_two_revisions_need_a_common_call_even_if_the_names_differ():
    a, b = signature("word, n"), signature("word, *, n")
    assert signatures.bind([a, b], ["a", 2], {})[:2] == (["a"], {"n": 2})
    with pytest.raises(signatures.Rejected):
        signatures.bind([signature("word,n,/"), b], ["a", 2], {})
    assert signatures.bind([signature("a"), signature("b")], [1], {}) == ([1], {}, False)


@pytest.mark.parametrize(
    "annotation,data,mismatch",
    [
        ("str|None", None, False),
        ("float", 2, False),
        ("int", True, True),
        ("int", "3", True),
        ("list[str]", {}, True),
        ("Mapping[str, int]", {"$ref": "s"}, False),
        ("Literal['a','b']", "a", False),
        ("Custom", {}, False),
        ("'Optional[str]'", None, False),
    ],
)
def test_annotations_flag_validation_errors_without_suppressing_the_input(
    annotation, data, mismatch
):
    assert signatures.bind([signature("n: " + annotation)], [data], {})[2] is mismatch


def test_annotation_mismatch_demotes_new_validation_error_but_not_valid_boundary():
    d = definition("def count(n: int): pass")
    ctx = Context("old", "new", "", (Target("t", "count", d, d),))
    probes = [prepare(ctx, Plan("t", args=[arg], origin="boundary:n")) for arg in ("long", 14)]
    assert [p.type_mismatch for p in probes] == [True, False]
    success = dict(stdout="1", exit_code=0, exception=None, message=None, timeout=False)
    failure = dict(success, stdout="", exit_code=1, exception="ValueError", message="out of range")
    rows = [
        Pair(
            str(i),
            python_executable="",
            python_version="",
            **runner.summarize([success] * 2, [failure] * 2),
        )
        for i in range(2)
    ]
    log = pipeline.Diagnostics()
    cards = pipeline.review(
        probes, rows, {"t": "module.py:count"}, [], (), diagnostics=log, include_side_effects=True
    )
    assert [card.finding.probe.args for card in cards] == [[14]]
    assert log.candidates[0]["priority"] < 3 and "注解" in log.candidates[0]["support"]


def test_mixed_steps_bind_receiver_constructor_and_methods():
    init = definition("def __init__(self, *, n): pass")
    put = definition("def put(self, v, /): pass")
    target = Target("t", "Store.put", put, put)
    ctx = Context(
        "old",
        "new",
        "",
        (target,),
        resources=(Resource("Store", "module.py", "Store", "self, *, n", {"put": "self,v,/"}),),
        members={
            ("module.py", "Store.__init__"): (init, init),
            ("module.py", "Store.put"): (put, put),
        },
    )
    with pytest.raises(signatures.Rejected):
        prepare(ctx, Plan("t", args=["x"]))
    seed = Plan(
        "t",
        adapter="sequence",
        receiver={"args": [2]},
        args=[{"kwargs": {"v": "x"}}, {"args": ["y"]}],
    )
    checked = prepare(ctx, seed)
    assert checked.plan.receiver == {"args": [], "kwargs": {"n": 2}} and checked.args[0][
        "args"
    ] == ["x"]
    assert seed.receiver == {"args": [2]} and seed.args[0] == {"kwargs": {"v": "x"}}
    scene = Plan(
        "t",
        adapter="scenario",
        args=[
            {"op": "new", "class": "Store", "save": "s", "args": [5]},
            {"op": "method", "method": "put", "on": "s", "kwargs": {"v": "x"}},
            {"op": "call", "on": "s", "kwargs": {"v": "y"}},
        ],
    )
    steps = prepare(ctx, scene).args
    assert steps[0]["kwargs"] == {"n": 5}
    assert [s["args"] for s in steps[1:]] == [["x"], ["y"]]


def test_upgrade_setup_is_written_by_the_old_definition_only():
    before = definition("def write(x): pass")
    after = definition("def write(x, extra): pass")
    ctx = Context("a", "b", "", (Target("t", "write", before, after),))
    seed = Plan(
        "t",
        adapter="scenario",
        args=[{"op": "call", "args": [5]}, {"op": "upgrade"}, {"op": "call", "args": [1]}],
    )
    with pytest.raises(signatures.Rejected, match="extra"):
        prepare(ctx, seed)
    d = definition("def write(x, *, option=0): pass")
    ready = replace(ctx, targets=(Target("t", "write", before, d),))
    assert prepare(ready, seed).args == seed.args


def test_actual_public_entry_and_factory_have_their_own_signatures(review_context):
    d = definition("def launch(*, token): pass")
    entry = Entry("public", "module.py", "launch", ("t1",), d, d)
    factory = replace(entry, adapter="http", routes=(("GET", "/"),))
    ctx = replace(review_context, entries=(entry, factory))
    assert prepare(ctx, Plan("t1", adapter="public", args=["data"])).kwargs == {"token": "data"}
    with pytest.raises(signatures.Rejected):
        prepare(ctx, Plan("t1", adapter="http", args=[{"method": "GET", "path": "/"}]))


@pytest.mark.parametrize("decorator,parameters", [("classmethod", "cls, n"), ("staticmethod", "n")])
def test_class_or_static_method_does_not_need_an_instance(decorator, parameters):
    d = definition(f"@{decorator}\ndef put({parameters}): pass")
    init = definition("def __init__(self, required): pass")
    ctx = Context(
        "a",
        "b",
        "",
        (Target("t", "Box.put", d, d),),
        members={("module.py", "Box.__init__"): (init, init)},
    )
    assert prepare(ctx, Plan("t", args=["x"])).args == ["x"]


def test_live_report_keeps_repaired_calls_and_counts_rejections(box, monkeypatch):
    def version(delta):
        return box.commit(
            f"class Counter:\n    def __init__(self, *, start): self.start=start\n    def add(self, x, /): return self.start+x+{delta}\n",
            f"Version {delta}",
        )

    before, after = version(0), version(1)
    ctx = context.collect(box.repo, before, after)
    target = next(t for t in ctx.targets if t.function == "Counter.add")
    valid = Plan(target.id, receiver={"args": [1]}, kwargs={"x": 4})
    invalid = replace(valid, receiver={})
    monkeypatch.setattr(pipeline.claims, "extract_with_fields", lambda *a, **kw: ([], ()))
    monkeypatch.setattr(pipeline.generate, "plan", lambda *a, **kw: [invalid, valid])
    result = pipeline.audit(
        box.repo, before, after, "delta", plan_only=True, include_side_effects=True
    )
    data = json.loads(json.dumps(result.as_dict()))
    assert data["signature_rejected_count"] == data["signature_repaired_count"] == 1
    assert not data["plans"][0]["probes"]
    batch = recordings.read(data, before, after, "delta")
    (probe,) = batch.probes
    assert probe.args == [4] and probe.plan.receiver == {"args": [], "kwargs": {"start": 1}}
    assert batch.pairs[0].old[0]["stdout"].strip() == "5"
    assert batch.pairs[0].new[0]["stdout"].strip() == "6"
    for index in (0, 1):
        bad = deepcopy(data)
        bad["issues"].pop(index)
        with pytest.raises(ValueError):
            recordings.read(bad, before, after, "delta")


def test_generated_class_parameters_respect_keyword_defaults_and_non_init_fields():
    cls = definition("""@dataclass(kw_only=True)
class Item:
    key: str
    labels: list = field(default_factory=list)
    created: int = field(init=False)
""")
    decl = signatures.signature(cls, True)
    assert list(decl.parameters) == ["key", "labels"]
    assert signatures.bind([decl], ["a"], {})[:2] == ([], {"key": "a"})
    with pytest.raises(signatures.Rejected):
        signatures.bind([decl], [], {})


def test_empty_step_metadata_is_not_an_empty_parameter():
    from aftermess.quality import weak_input

    q = Probe(Plan("t", adapter="sequence"), [{"args": [12], "kwargs": {}}], {})
    old = dict(stdout="1", exit_code=0, exception=None, message=None, timeout=False)
    new = dict(old, stdout="", exit_code=1, exception="ValueError", message="limit")
    assert not weak_input(q, old, new)
    assert weak_input(replace(q, args=[{"args": [""], "kwargs": {}}]), old, new)
