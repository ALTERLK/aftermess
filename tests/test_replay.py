from dataclasses import replace

import pytest

from aftermess import adapters, context, generate, mutate, replay, runner
from aftermess.schema import Plan


def _write(box, name, text):
    (box.repo / name).write_bytes(text.encode())
    box.git("add", name)


def _run(box, ctx, plan):
    script = box.root / "example.py"
    script.write_text(adapters.render(mutate.expand(plan)[0], ctx), encoding="utf-8")
    (pair,) = runner.run_pair(box.repo, ctx.old, ctx.new, [script])
    return pair


def test_priority_and_shared_receiver_history_from_unchanged_file(box, offline):
    source = """\
class Queue:
    def __init__(self, start, *, unit):
        self.n = start
        self.unit = unit
    def advance(self, step):
        self.n += step
    def read(self, *, scale):
        self.n += scale
        return self.n
"""
    _write(
        box,
        "client.py",
        """\
from sample import Queue as Q
def display():
    label = "x"
    q = Q(3, unit=label)
    q.advance(7)
    q.read(scale=2)
    return q.read(scale=4)
""",
    )
    a = box.commit(source, "Initial")
    b = box.commit(source.replace("return self.n", "return self.n*2"), "Scale output")
    ctx = context.collect(box.repo, a, b)
    opts = offline({"plans": [{"target": "t1", "kwargs": {"scale": k}} for k in (0, 1)]})
    plans = generate.plan([], ctx, include_side_effects=True, **opts)
    assert all(p.origin.startswith("replay:unchanged:client.py") for p in plans[:2])
    plan = plans[1]
    assert plan.receiver == {"args": [3], "kwargs": {"unit": "x"}}
    assert plan.adapter == "sequence" and plan.args == [
        {"method": "advance", "args": [7], "kwargs": {}},
        {"args": [], "kwargs": {"scale": 2}},
        {"args": [], "kwargs": {"scale": 4}},
    ]
    pair = _run(box, ctx, plan)
    assert pair.stable
    assert [pair.old[0]["stdout"].strip(), pair.new[0]["stdout"].strip()] == ["16", "32"]
    fake = replace(plan, args=[{"method": "erase"}, *plan.args[1:]])
    with pytest.raises(ValueError, match="Invalid call"):
        adapters.render(mutate.expand(fake)[0], ctx)
    assert opts["provider"].call_count == 1


def test_caller_code_is_never_executed_or_guessed(box):
    _write(
        box,
        "client.py",
        """\
from sample import choose
import json
def run(unknown):
    tag = "item"
    choose(json.dumps({"a":tag}), label=tag)
    choose(unknown)
    choose(open("secret").read())
    if unknown:
        tag = "changed"
    choose(tag)
raise AssertionError
""",
    )
    a = box.commit("def choose(x,label=None): return x\n", "Initial")
    b = box.commit("def choose(x,label=None): return x.strip()\n", "Trim")
    ctx = context.collect(box.repo, a, b)
    (p,) = ctx.replays
    assert p.args == ['{"a": "item"}'] and p.kwargs == {"label": "item"}
    assert p.origin.startswith("replay:unchanged")
    assert not (box.repo / "secret").exists()


def test_dynamic_constructor_reuses_a_compatible_real_provider(box):
    _write(
        box, "client.py", "from sample import Service\ndef app(source): return Service(source)\n"
    )
    _write(box, "provider.py", "class Provider:\n    def find(self): return [3,5]\n")
    a = box.commit(
        """\
class Service:
    def __init__(self, provider):
        self.provider = provider
    def _lookup(self):
        return self.provider.find()
    def query(self, kind):
        return self._lookup()
""",
        "Before",
    )
    _write(
        box,
        "test_usage.py",
        "from sample import Service\nService(make(), cache()).query('status')\n",
    )
    b = box.commit(
        """\
class Service:
    def __init__(self, provider, cache=None):
        self.cache = cache
    def query(self, kind):
        return self.cache is None
""",
        "After",
    )
    ctx = context.collect(box.repo, a, b)
    keys = {t.function: t.id for t in ctx.targets}
    prefix = [
        {"op": "new", "class": "Provider", "save": "source"},
        {"op": "new", "class": "Service", "args": [{"$ref": "source"}], "save": "service"},
    ]
    plan = Plan(
        keys["Service._lookup"], adapter="scenario", args=[*prefix, {"op": "call", "on": "service"}]
    )
    incompatible = replace(
        plan, args=[prefix[0], {**prefix[1], "args": [{"$ref": "source"}, None]}]
    )
    (p,) = replay.recover(ctx, [incompatible, plan])
    assert p.target == keys["Service.query"] and p.args[:-1] == prefix
    assert p.args[-1]["args"] == ["status"]
    assert p.origin.startswith("adapted:") and not p.claim_id
    pair = _run(box, ctx, p)
    assert pair.old[0]["stdout"].strip() == "[[3, 5]]" and pair.new[0]["stdout"].strip() == "[true]"


def test_unchanged_procedural_history_does_not_cross_scopes(box):
    _write(
        box,
        "frontend.py",
        """\
from sample import touch
DEFAULT = 'a'
def first():
    touch(DEFAULT)
    touch(key='b')
def second(DEFAULT):
    touch(DEFAULT)
    touch('c')
""",
    )
    old = box.commit("def touch(key): return key\n", "Old")
    new = box.commit("def touch(key): return key.upper()\n", "New")
    ctx = context.collect(box.repo, old, new)
    first, second, other = ctx.replays
    assert first.args == ["a"]
    assert second.adapter == "sequence" and second.args == [
        {"args": ["a"], "kwargs": {}},
        {"args": [], "kwargs": {"key": "b"}},
    ]
    assert other.adapter == "direct" and other.args == ["c"]


def test_unchanged_alternatives_preserve_shared_setup_without_merging_paths(box):
    _write(
        box,
        "client.py",
        """\
from sample import Timer
def read(enabled):
    t = Timer(5)
    t.tick(2)
    if enabled:
        t.tick(3)
        t.read(mode="first")
    else:
        t.read(mode="second")
    t.read(mode="unknown")
""",
    )
    src = """\
class Timer:
    def __init__(self, x):
        self.x = x
    def tick(self, n):
        self.x += n
    def read(self, *, mode):
        return self.x
"""
    old = box.commit(src, "Before")
    new = box.commit(src.replace("return self.x", "return -self.x"), "After")
    ctx = context.collect(box.repo, old, new)
    first, second = ctx.replays
    assert first.receiver == second.receiver == {"args": [5], "kwargs": {}}
    assert first.args[:-1] == [{"method": "tick", "args": [n], "kwargs": {}} for n in [2, 3]]
    assert second.args[:-1] == first.args[:1]
    assert [p.args[-1]["kwargs"] for p in ctx.replays] == [{"mode": "first"}, {"mode": "second"}]


def test_unchanged_nested_blocks_replay_literal_calls_without_executing_guards(box):
    _write(
        box,
        "client.py",
        """\
from sample import display
def visit():
    try:
        for item in things():
            if check(item):
                display("one")
    except Exception:
        display("two")
    finally:
        display("three")
""",
    )
    old = box.commit("def display(x): return x\n", "Before")
    new = box.commit("def display(x): return x.lower()\n", "After")
    ctx = context.collect(box.repo, old, new)
    assert [p.args for p in ctx.replays] == [["one"], ["two"], ["three"]]
    assert all(
        p.adapter == "direct" and p.origin.startswith("replay:unchanged:") for p in ctx.replays
    )


def test_legacy_shape_uses_recorded_arity_and_independent_values(box):
    _write(box, "client.py", "from sample import notify\ndef app(tag,text): notify(tag,text)\n")
    old = box.commit("def notify(a,b): print(a,b)\n", "Old")
    _write(
        box,
        "test_calls.py",
        "from sample import notify\nnotify('x','hello',1)\nnotify('y','report',2)\n",
    )
    new = box.commit("def notify(a,b,c=0): print(a,b,c)\n", "New")
    ctx = context.collect(box.repo, old, new)
    rows = list(replay.legacy(ctx))
    assert [p.args for p in rows] == [
        ["x", "hello"],
        ["y", "report"],
        ["y", "hello"],
        ["x", "report"],
    ]
    assert all(p.observe == "stdout" and p.claim_id is None for p in rows)
    example = Plan(ctx.targets[0].id, args=["team", "header\ndetail", 0], origin="branch:entry")
    (older,) = replay.legacy(ctx, [example])
    assert older.args == example.args[:2] and older.origin == "legacy:branch:entry"
    assert not list(replay.legacy(ctx, [replace(example, kwargs={"unknown": True})]))
