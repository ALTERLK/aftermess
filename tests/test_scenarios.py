import ast
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from aftermess import adapters, context, model, resources, runner, scenarios
from aftermess._external import _Encoder, _respond
from aftermess.schema import Plan, Probe, Resource, Service, parse_plans

CODE = """\
from pathlib import Path
from urllib.request import urlopen
import os

class Library:
    def __init__(self):
        self.items = []
    def record(self, item):
        self.items.append(item)
    def values(self):
        return list(self.items)

def ingest(folder, library, scale=1):
    n=sum(len(f.read_text()) for f in folder.glob('*'))
    library.record(n*scale)
    return n*scale

def update(file):
    text = file.read_text() if file.exists() else ''
    file.write_text(text+'A')
    return file.read_text()

def fetch():
    prefix = os.getenv("TEST_MODE","default")
    return prefix + urlopen("https://offline.invalid/").read().decode()

def broken():
    return urlopen("https://offline.invalid/")
"""


def run_scripts(box, ctx, plans):
    files = []
    for i, p in enumerate(plans):
        f = box.root / f"m{i}.py"
        f.write_bytes(adapters.render(Probe(p, p.args, p.kwargs), ctx).encode())
        files.append(f)
    return runner.run_pair(box.repo, ctx.old, ctx.new, files)


def test_real_state_ordered_boundary_replies_and_upgrade(box):
    before = box.commit(CODE, "First")
    revised = (
        CODE.replace("n*scale", "n*scale+1")
        .replace("text+'A'", "text+'B'")
        .replace("return prefix +", "return prefix.upper() +")
        .replace("    return urlopen", "    return 1, urlopen")
    )
    after = box.commit(revised, "Second")
    ctx = context.collect(box.repo, before, after)
    ids = {t.function: t.id for t in ctx.targets}
    file = {"$path": "data/v.txt"}
    new = {"op": "new", "class": "Library", "save": "catalog"}
    call = {"op": "call", "args": [{"$path": "data"}, {"$ref": "catalog"}]}
    write = {"op": "write", "path": "data/v.txt", "text": "a", "repeat": 3}
    steps = [
        new,
        write,
        call,
        {**write, "text": "bc"},
        {**call, "kwargs": {"scale": 2}},
        {"op": "delete", "path": "data/v.txt"},
        call,
        {"op": "method", "on": "catalog", "method": "values"},
    ]
    ordinary = Plan(ids["ingest"], adapter="scenario", args=steps)
    observe = replace(
        ordinary, watch={"class": "Library", "method": "record", "parameters": ["item"]}
    )
    migrate = Plan(
        ids["update"],
        adapter="scenario",
        args=[
            {"op": "mkdir", "path": "data"},
            {"op": "call", "args": [file]},
            {"op": "upgrade"},
            {"op": "read", "path": "data/v.txt"},
            {"op": "call", "args": [file]},
            {"op": "read", "path": "data/v.txt"},
        ],
    )
    (fetch,) = parse_plans(
        {
            "plans": [
                {
                    "target": ids["fetch"],
                    "adapter": "scenario",
                    "args": [{"op": "call"}, {"op": "call"}],
                    "env": {"TEST_MODE": "x"},
                    "stubs": {"urllib.request.urlopen": [{"return": "one"}, {"return": "two"}]},
                }
            ]
        }
    )
    fail = replace(
        fetch,
        stubs={
            "urllib.request.urlopen": [
                {"return": "first"},
                {"raise": {"type": "TimeoutError", "message": "interrupted"}},
            ]
        },
    )
    side = Plan(ids["broken"])
    pairs = run_scripts(box, ctx, [ordinary, observe, migrate, fetch, fail, side])
    assert all(p.stable for p in pairs)

    def both(pair):
        for x in pair.old + pair.new:
            assert x["exit_code"] == 0, x
        return [json.loads(group[0]["stdout"]) for group in (pair.old, pair.new)]

    assert both(pairs[0]) == [[3, 12, 0, [3, 12, 0]], [4, 13, 1, [4, 13, 1]]]
    assert both(pairs[1]) == [
        [{"item": 3}, {"item": 12}, {"item": 0}],
        [{"item": 4}, {"item": 13}, {"item": 1}],
    ]
    assert both(pairs[2]) == [["A", "AA", "AA"], ["A", "AB", "AB"]]
    assert both(pairs[3]) == [["xone", "xtwo"], ["Xone", "Xtwo"]]
    assert all(
        r["exception"] == "TimeoutError" and r["message"] == "interrupted"
        for r in pairs[4].old + pairs[4].new
    )
    assert all("Blocked by local offline run" in r["message"] for r in pairs[5].old + pairs[5].new)
    assert not (box.repo / "data").exists()


def test_catalog_uses_only_external_protocols_and_real_project_constructors():
    src = ast.parse("""
from external import ChatClient, TextEncoder
from local import InternalClient
from time import time as timestamp
class Repository:
    def insert(self,v): pass
    def _private(self): pass
def run():
    return [ChatClient().chat.completions.create(),timestamp(),InternalClient(),
            TextEncoder().encode([]),TextEncoder().get_embedding_dimension()]
""")
    files = {"local.py": src}
    catalog, services, _ = resources.catalog(files, files)
    assert {x.id: x.kind for x in services} == {
        "external.ChatClient": "chat",
        "external.TextEncoder": "vectors",
        "time.time": "clock",
    }
    assert catalog[0].name == "Repository" and set(catalog[0].methods) == {"insert"}
    encoder = _Encoder()
    vectors = encoder.encode(["test", "another"]).tolist()
    assert len(vectors) == 2 and len(vectors[0]) == encoder.get_embedding_dimension()
    assert vectors[0] != vectors[1] and vectors[0] == encoder.encode("test")


def test_boundary_script_can_stream_then_raise_or_request_a_tool():
    class ServiceError(Exception):
        def __init__(self, text, *, body, response):
            super().__init__(text)
            self.response = response

    service = SimpleNamespace(ServiceError=ServiceError)
    data = [
        {"return": {"tools": [{"name": "read", "arguments": {"part": 2}}]}},
        {"return": "hello"},
        {"chunks": ["x", "y"], "raise": {"type": "ServiceError", "status": 400}},
    ]
    calls = []
    send = _respond("chat", service, data, calls, "service")().chat.completions.create
    call = send().choices[0].message.tool_calls[0]
    assert call.function.name == "read" and json.loads(call.function.arguments) == {"part": 2}
    assert send().choices[0].message.content == "hello"
    stream = send(stream=True)
    assert [next(stream).choices[0].delta.content for _ in range(2)] == ["x", "y"]
    with pytest.raises(ServiceError) as error:
        next(stream)
    assert error.value.response.status_code == 400 and len(calls) == 3
    with pytest.raises(RuntimeError, match="exhausted"):
        send()


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "write", "path": "../file", "text": "a"},
        {"op": "write", "path": "C:\\escape", "text": "a"},
        {"op": "write", "path": "a", "text": "b" * 20000, "repeat": 64},
        {"op": "read", "path": "/etc/test"},
        {"op": "delete", "path": ".git/index"},
        {"op": "new", "class": "External", "save": "x"},
        {"op": "method", "on": "x", "method": "__dict__"},
        {"op": "call", "args": [{"$ref": "future"}]},
        {"op": "call", "kwargs": {"x": {"$path": "../outside"}}},
        {"op": "call", "args": [{"$object": {"value": 1}}]},
        {"op": "upgrade"},
        {"op": "exec", "cmd": "ls"},
    ],
)
def test_rejects_unsafe_or_incomplete_steps(review_context, bad):
    p = Plan("t1", adapter="scenario", args=[bad, {"op": "call"}])
    with pytest.raises(ValueError):
        adapters.render(Probe(p, p.args, {}), review_context)


def test_no_internal_patching_or_environment_injection(review_context):
    ctx = replace(
        review_context,
        variables=("ACCESS_TOKEN", "PYTHONHOME"),
        services=(Service("time.time", "clock"),),
        resources=(Resource("Reader", "lib.py", "Reader", "", {"read": "self, item"}),),
    )
    for options in [
        {"env": {"ACCESS_TOKEN": "real-looking-input"}},
        {"env": {"PYTHONHOME": "other"}},
        {"stubs": {"Reader.read": [{"return": 1}]}},
        {"stubs": {"time.time": [{"raise": {"type": "SystemExit"}}]}},
        {"watch": {"class": "Reader", "method": "read", "parameters": ["nonexistent"]}},
        {"receiver": {"attrs": {"internal": 5}}},
        {"adapter": "mock", "args": [{"$object": {}}]},
        {"adapter": "sequence", "args": [{"args": [{"$return": 2}]}]},
    ]:
        p = Plan("t1", **options)
        with pytest.raises(ValueError):
            adapters.render(Probe(p, p.args, {}), ctx)
    p = Plan(
        "t1", env={"ACCESS_TOKEN": "offline-placeholder"}, stubs={"time.time": [{"return": 1}]}
    )
    assert scenarios.options(ctx, p)["services"]["time.time"]["kind"] == "clock"


def test_external_stubs_are_validated_before_startup(review_context):
    p = Plan("t1", stubs={"service": [{"raise": {"type": "BaseException"}}]})
    with pytest.raises(ValueError):
        scenarios.options(review_context, p)


def test_scenario_instructions_and_exposed_schemas():
    for task in ("generate", "generate_branches"):
        prompt = model.prompt(task)
        assert "MULTI-STEP scenario per supplied claim" in prompt
        assert "upgrade" in prompt and "catalog.services" in prompt
        assert "$object" not in prompt and "$return" not in prompt
    tree = ast.parse("""
actions = [{"name":"add","parameters":{"properties":{"n":{"type":"integer"}}}},
           {"name":"stop","parameters":{"properties":{}}}]
""")
    assert resources.actions({"catalog.py": tree}) == {"add": ("n",), "stop": ()}


def test_profile_worker_thread_and_keep_async_clock_independent(box):
    source = """\
import asyncio, time
class Log:
    def add(self, amount):
        return amount
def worker():
    log = Log()
    return log.add(time.monotonic())
async def transfer():
    await asyncio.sleep(0)
    return [await asyncio.to_thread(worker),await asyncio.to_thread(worker)]
"""
    old = box.commit(source, "Before")
    new = box.commit(
        source.replace("return [await", "result = [await") + "    return result\n", "After"
    )
    ctx = context.collect(box.repo, old, new)
    watch = {"class": "Log", "method": "add", "parameters": ["amount"]}
    plan = Plan(
        ctx.targets[0].id, watch=watch, stubs={"time.monotonic": [{"return": 1}, {"return": 2}]}
    )
    (pair,) = run_scripts(box, ctx, [plan])
    for item in pair.old + pair.new:
        assert item["exit_code"] == 0, item
        assert json.loads(item["stdout"]) == [{"amount": 1}, {"amount": 2}]


def test_method_and_public_app_are_linked_through_registered_service(box):
    source = """\
class Ledger:
    def total(self, start): return start
def create_app():
    @app.get('/balance')
    def total(request): return request.state.ledger.total(1)
    return app
"""
    old = box.commit(source, "Before")
    new = box.commit(source.replace("return start", "return start+2"), "After")
    ctx = context.collect(box.repo, old, new)
    (entry,) = [e for e in ctx.entries if e.adapter == "http"]
    assert entry.related_routes == ((ctx.targets[0].id, "GET", "/balance"),)


def test_mutate_hyphenated_credential_header():
    from aftermess import mutate
    from aftermess.schema import Mutation

    seed = Plan(
        "t",
        adapter="http",
        args=[{"headers": {"X-Secret": "value"}}],
        mutations=(Mutation("args[0].headers.X-Secret", "upper"),),
    )
    assert mutate.expand(seed)[1].args[0]["headers"]["X-Secret"] == "VALUE"


def test_real_dispatcher_calls_only_configured_external_callbacks(box):
    code = """\
class Dispatcher:
    def __init__(self, remote_actions: dict[str,object] | None=None, local: dict=None):
        self.n=0
        self.handlers=remote_actions or {}
    def run(self, action, value):
        self.n+=1
        return [self.n, self.handlers[action](value)]
"""
    old = box.commit(code, "Old")
    new = box.commit(code.replace("self.n+=1", "self.n+=2"), "New")
    ctx = context.collect(box.repo, old, new)
    assert resources.describe(ctx, ctx.targets)["external_mappings"] == {
        "Dispatcher": ("remote_actions",)
    }
    stub = {"Dispatcher.remote_actions.send": [{"return": "a"}, {"return": "b"}]}
    p = Plan(
        ctx.targets[0].id,
        adapter="sequence",
        stubs=stub,
        args=[{"args": ["send", 123], "repeat": 2}],
    )
    bad = replace(p, stubs={"Dispatcher.local.send": [{"return": 1}]})
    with pytest.raises(ValueError):
        adapters.render(Probe(bad, bad.args, {}), ctx)
    step = {"op": "new", "class": "Dispatcher", "save": "d"}
    scene = replace(
        p,
        adapter="scenario",
        args=[step, {"op": "call", "on": "d", "args": ["send", 3], "repeat": 2}],
    )
    pair, history = run_scripts(box, ctx, [p, scene])
    for record in pair.old + pair.new + history.old + history.new:
        assert record["exit_code"] == 0, record
    assert json.loads(pair.old[0]["stdout"]) == [2, "b"]
    assert json.loads(pair.new[0]["stdout"]) == [4, "b"]
    assert json.loads(history.old[0]["stdout"]) == [[1, "a"], [2, "b"]]
    assert json.loads(history.new[0]["stdout"]) == [[2, "a"], [4, "b"]]


def test_async_boundary_returns_replies_and_stream_interruptions():
    import asyncio

    replies = [
        {"return": "hello"},
        {"chunks": ["first", "second"], "raise": {"type": "TimeoutError"}},
    ]

    async def run():
        client = _respond("chat", SimpleNamespace(), replies, [], "abc.AsyncClient")()
        create = client.chat.completions.create
        reply = await create()
        assert reply.choices[0].message.content == "hello"
        data = []
        with pytest.raises(TimeoutError):
            async for frame in await create(stream=True):
                data.append(frame.choices[0].delta.content)
        assert data == ["first", "second"]

    asyncio.run(run())


def test_redundant_receiver_and_shared_folder_inputs_use_real_state(box):
    old_source = """from pathlib import Path

class Ledger:
    def __init__(self, folder):
        self.path=Path(folder)
    def value(self):
        return int(self.path.read_text()) if self.path.exists() else 0

def collect(folder, ledger, *, copies=1):
    total=ledger.value()+len(list(folder.glob('*.log')))*copies
    ledger.path.write_text(str(total))
    return total
"""
    old = box.commit(old_source, "Before")
    new = box.commit(old_source.replace("return total", "return total + 10"), "After")
    ctx = context.collect(box.repo, old, new)
    key = next(t.id for t in ctx.targets if t.function == "collect")
    first = {"op": "write", "path": "data/example.log", "text": "a"}
    create = {"op": "new", "class": "Ledger", "args": [{"$strpath": "ledger"}], "save": "book"}
    call = {"op": "call", "on": "book", "args": [{"$path": "data"}, {"$ref": "book"}]}
    inspect_value = {"op": "method", "on": "book", "method": "value", "record": False}
    raw = Plan(key, adapter="scenario", claim_id="k", args=[first, create, call, inspect_value])
    plain = scenarios.shared_argument(ctx, raw)
    assert "on" not in plain.args[2] and raw.args[2]["on"] == "book"
    other = replace(raw, args=[first, create, {**call, "on": "unknown"}])
    with pytest.raises(ValueError, match="Wrong target receiver"):
        adapters.render(Probe(other, scenarios.shared_argument(ctx, other).args, {}), ctx)
    # Removing a redundant receiver must not allow references from the writer.
    late = scenarios.shared_argument(
        ctx, replace(raw, args=[first, create, call, {"op": "upgrade"}, call])
    )
    with pytest.raises(ValueError, match="Unknown state reference"):
        adapters.render(Probe(late, late.args, {}), ctx)
    another = replace(plain, args=[first, create, {**plain.args[2], "kwargs": {"copies": 3}}])
    variants = list(scenarios.file_variants(ctx, [other, plain, another]))
    assert [p.origin for p in variants] == [
        "state:repeat",
        "state:options",
        "state:delete",
        "state:upgrade",
    ]
    assert all(not v.claim_id and not v.check and not v.mutations for v in variants)
    pairs = run_scripts(box, ctx, variants)
    assert all(r.stable for r in pairs)
    assert [json.loads(r.old[0]["stdout"]) for r in pairs] == [
        [1, 1, 2, 2],
        [1, 1, 4, 4],
        [2, 2, 3, 3],
        [2, 2],
    ]
    assert [json.loads(r.new[0]["stdout"]) for r in pairs] == [
        [11, 1, 12, 2],
        [11, 1, 14, 4],
        [12, 2, 13, 3],
        [12, 2],
    ]
    assert not list(
        scenarios.file_variants(
            ctx, [replace(plain, args=[{**first, "path": "outside.log"}, create, *plain.args[2:]])]
        )
    )
