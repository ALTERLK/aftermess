import json
from dataclasses import replace

import pytest

from aftermess import adapters, context, mutate, runner
from aftermess.schema import Plan, Probe


def test_fixed_harness_handles_literals_external_replies_and_stateful_async_calls(box):
    original = """\
def echo(x):
    print(x)
    return x

class Store:
    def value(self,name):
        from urllib.request import urlopen
        return int(urlopen(name).read())

class Bucket:
    def __init__(self, initial=0):
        self.store = Store()
        self.total = initial

    async def push(self, name):
        self.total += self.store.value(name)
        return self.total
"""
    a = box.commit(original, "Before")
    b = box.commit(
        original.replace("return x", "return [x]").replace("+= self", "+= 2 * self"), "After"
    )
    ctx = context.collect(box.repo, a, b)
    ids = {t.function: t.id for t in ctx.targets}
    literal = "'); raise SystemExit(99) #\n斜杠\\"
    stubs = {"urllib.request.urlopen": [{"return": "3", "repeat": 3}]}
    single = Plan(target=ids["Bucket.push"], stubs=stubs, args=["one"])
    seq = replace(
        single,
        adapter="sequence",
        args=[{"args": ["one"], "repeat": 2}, {"kwargs": {"name": "two"}}],
    )
    echo = Plan(target=ids["echo"], args=[literal])
    plans = [
        echo,
        replace(echo, observe="stdout"),
        replace(echo, observe="exception"),
        single,
        seq,
        replace(seq, observe="calls"),
        replace(single, receiver={"args": [7]}),
    ]
    paths = []
    for i, plan in enumerate(plans):
        p = box.root / f"input{i}.py"
        (probe,) = mutate.expand(plan)
        p.write_text(adapters.render(probe, ctx), encoding="utf-8")
        paths.append(p)
    pairs = runner.run_pair(box.repo, a, b, paths)
    assert all(
        p.stable and p.old[0]["exit_code"] == 0 and p.new[0]["exit_code"] == 0 for p in pairs
    )
    assert json.loads(pairs[0].old[0]["stdout"]) == literal
    assert json.loads(pairs[0].new[0]["stdout"]) == [literal]
    assert pairs[1].old[0]["stdout"].splitlines() == literal.splitlines()
    assert pairs[2].old[0]["stdout"].strip() == "null"
    assert [
        (json.loads(pairs[i].old[0]["stdout"]), json.loads(pairs[i].new[0]["stdout"]))
        for i in (3, 4, 6)
    ] == [(3, 6), (9, 18), (10, 13)]
    assert [x["args"] for x in json.loads(pairs[5].new[0]["stdout"])] == [["one"], ["one"], ["two"]]


def test_runtime_binds_moved_targets_to_the_right_revision(box):
    old = box.commit("def label(value): return value\n", "Original")
    (box.repo / "helper.py").write_bytes(b"def transform(value): return value.upper()\n")
    box.git("add", "helper.py")
    new = box.commit("from helper import transform as label\n", "Re-export")
    ctx = context.collect(box.repo, old, new)
    scripts = []
    for fn in ("label", "transform"):
        t = next(t for t in ctx.targets if t.function == fn)
        (probe,) = mutate.expand(Plan(target=t.id, args=["test"]))
        script = box.root / (fn + ".py")
        script.write_text(adapters.render(probe, ctx), encoding="utf-8")
        scripts.append(script)
    alias, added = runner.run_pair(box.repo, old, new, scripts)
    assert json.loads(alias.old[0]["stdout"]) == "test"
    assert json.loads(alias.new[0]["stdout"]) == "TEST"
    assert added.old[0]["exception"] == "ImportError"
    assert json.loads(added.new[0]["stdout"]) == "TEST"


@pytest.mark.parametrize(
    "overrides",
    [
        {"target": "unknown"},
        {"adapter": "eval"},
        {"observe": "source"},
        {"adapter": "mock", "args": [{"$import": "other"}]},
        {"adapter": "mock", "args": [{"$object": {"__class__": "data"}}]},
        {"receiver": {"args": []}},
        {"args": ["x"], "kwargs": []},
        {"adapter": "sequence", "args": []},
        {"adapter": "sequence", "args": [{"args": [], "method": "other"}]},
        {"adapter": "sequence", "args": [{"repeat": True}]},
        {"adapter": "sequence", "args": [{"repeat": 0}]},
        {"adapter": "sequence", "args": [{"repeat": 30}, {"repeat": 3}]},
        {"adapter": "sequence", "args": [{"args": "bad"}]},
    ],
)
def test_rejects_non_whitelisted_instructions(review_context, overrides):
    plan = replace(Plan(target="t1"), **overrides)
    with pytest.raises(ValueError):
        adapters.render(Probe(plan, plan.args, plan.kwargs), review_context)


@pytest.mark.parametrize(
    "file,name",
    [
        ("../outside.py", "clean"),
        ("C:\\outside.py", "clean"),
        ("src/invalid-name.py", "clean"),
        ("src/a.py", "__getattribute__"),
        ("src/a.py", "Dummy.__dict__.clean"),
        ("src/a.py", "clean()"),
    ],
)
def test_rejects_unsafe_bindings(review_context, file, name):
    (t,) = review_context.targets
    target = replace(t, function=name, new=replace(t.new, file=file))
    with pytest.raises(ValueError):
        adapters.render(
            Probe(Plan(target="t1"), [], {}), replace(review_context, targets=(target,))
        )


def test_callable_instance_and_non_importable_local_class(box):
    text = """\
class Render:
    def __call__(self, s):
        return s.upper()

class Capture:
    def __init__(self):
        class Handler:
            def handle(self):
                return 1
        self.cls = Handler
"""
    old = box.commit(text, "Before")
    new = box.commit(text.replace("upper()", "lower()").replace("return 1", "return 2"), "After")
    ctx = context.collect(box.repo, old, new)
    scripts = []
    for i, (name, args) in enumerate(
        [("Capture.__init__.Handler.handle", []), ("Render.__call__", ["Hi"])]
    ):
        target = next(t for t in ctx.targets if t.function == name)
        probe = Probe(Plan(target=target.id), args, {})
        p = box.root / f"p{i}.py"
        p.write_text(adapters.render(probe, ctx), encoding="utf-8")
        scripts.append(p)
    local, render = runner.run_pair(box.repo, old, new, scripts)
    assert local.observed == "error"
    assert local.old[0]["exception"] == local.new[0]["exception"] == "ImportError"
    assert json.loads(render.old[0]["stdout"]) == "HI"
    assert json.loads(render.new[0]["stdout"]) == "hi"
