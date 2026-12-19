import json
from dataclasses import replace

import pytest

from aftermess import adapters, context, entrypoints, generate, runner, signatures
from aftermess.schema import Plan, Probe, parse_plans


def execute(box, ctx, plans):
    scripts = []
    for idx, plan in enumerate(plans):
        file = box.root / f"p{idx}.py"
        file.write_bytes(adapters.render(Probe(plan, plan.args, plan.kwargs), ctx).encode())
        scripts.append(file)
    pairs = runner.run_pair(box.repo, ctx.old, ctx.new, scripts)
    for p in pairs:
        assert p.stable and p.old[0]["exit_code"] == p.new[0]["exit_code"] == 0, p
        yield tuple(json.loads(item[0]["stdout"]) for item in (p.old, p.new))


def test_command_arguments_main_guard_and_exit_status(box):
    code = """\
import argparse,sys

def main():
    p=argparse.ArgumentParser()
    p.add_argument("name")
    value=p.parse_args().name
    print("hello",value)
    print("status",file=sys.stderr)
    raise SystemExit(2)
if __name__=="__main__":
    main()
"""
    a = box.commit(code, "First")
    b = box.commit(
        code.replace('"hello"', '"hi"').replace("SystemExit(2)", "SystemExit(0)"), "Next"
    )
    ctx = context.collect(box.repo, a, b)
    (entry,) = ctx.entries
    assert entry.adapter == "cli" and entry.options
    arg = "a b; exit 33"
    (plan,) = parse_plans(
        {
            "plans": [
                {"adapter": "cli", "entry": entry.id, "target": entry.targets[0], "args": [arg]}
            ]
        }
    )
    ((old, new),) = execute(box, ctx, [plan])
    assert old == {"stdout": "hello " + arg + "\n", "stderr": "status\n", "exit_code": 2}
    assert new == {"stdout": "hi " + arg + "\n", "stderr": "status\n", "exit_code": 0}


def test_route_options_to_same_module_only_for_a_parameterless_method(box):
    code = """\
import sys
class Banner:
    def show(self):
        print(sys.argv[1], 'sun')
if __name__ == '__main__':
    Banner().show()
"""
    old = box.commit(code, "Morning")
    new = box.commit(code.replace("sun", "moon"), "Evening")
    ctx = context.collect(box.repo, old, new)
    (target,) = ctx.targets
    plan = Plan(target.id, args=["--color", "blue"])
    issues = []
    command = entrypoints.route(ctx, plan, issues)
    assert command.adapter == "cli" and command.entry == issues[0]["entry"]
    probe = Probe(plan, plan.args, {})
    checked, _ = adapters.prepare(probe, ctx)
    assert checked.plan == command
    empty = replace(plan, receiver={"args": [], "kwargs": {}})
    assert entrypoints.route(ctx, empty, []) == command
    explicit = replace(plan, receiver={"args": ["state"]})
    assert entrypoints.route(ctx, explicit, []) == explicit
    ((first, second),) = execute(box, ctx, [command])
    assert first["stdout"] == "--color sun\n" and second["stdout"] == "--color moon\n"
    unrelated = replace(ctx.entries[0], file="other.py")
    for entries in ((), (unrelated,)):
        with pytest.raises(signatures.Rejected):
            adapters.prepare(probe, replace(ctx, entries=entries))
    one_arg = replace(target.new, source="def show(self, value): return value")
    changed = replace(ctx, targets=(replace(target, new=one_arg, old=one_arg),))
    assert entrypoints.route(changed, plan, []) == plan
    plain = replace(plan, args=["blue"])
    assert entrypoints.route(ctx, plain, []) == plain


def test_route_wraps_a_value_in_the_callers_public_request(box):
    first = box.commit('def show(data: dict): return data["label"]\n', "Original")
    second = box.commit(
        'def _trim(value): return value.strip()\ndef show(data:dict): return _trim(data["label"])\n',
        "Changed",
    )
    ctx = context.collect(box.repo, first, second)
    t = next(t for t in ctx.targets if t.function == "_trim")
    plan = entrypoints.route(ctx, Plan(t.id, args=[" x "]), [])
    assert plan.adapter == "public" and plan.args == [{"label": " x "}]
    assert list(execute(box, ctx, [plan])) == [(" x ", "x")]
    from aftermess.schema import Mutation

    seq = Plan(
        t.id,
        adapter="sequence",
        args=[{"args": ["x"]}, {"args": [" y "]}],
        mutations=(Mutation(path="args[1].args[0]", op="upper"),),
    )
    mapped = entrypoints.route(ctx, seq, [])
    assert mapped.mutations[0].path == "args[1].args[0].label"
    assert list(execute(box, ctx, [mapped])) == [(" y ", "y")]


def test_route_matches_arguments_and_prefers_the_immediate_caller(box):
    original = """\
def outer(x, y): return wrap(x, y)
def send(connection: Client, name: str): return connection.write(name)
def wrap(name: str, opts: "dict | None"):
    return name
"""
    changed = (
        original.replace("connection.write(name)", "_encode(name, {})").replace(
            "return name", "return _encode(name, opts)"
        )
        + "\ndef _encode(name,opts): return name.upper()\n"
    )
    ctx = context.collect(
        box.repo, box.commit(original, "Existing entry points"), box.commit(changed, "Encode")
    )
    target = next(t for t in ctx.targets if t.function == "_encode")
    for args in [["item", {}], ["item", None]]:
        picked = entrypoints.route(ctx, Plan(target.id, args=args), [])
        assert picked.entry.endswith(":wrap")
    send = next(e for e in ctx.entries if e.function == "send")
    assert not entrypoints._compatible(send.new, Plan(target.id, args=["item", "label"]))
    wrapper = next(e for e in ctx.entries if e.function == "wrap")
    assert not entrypoints._compatible(
        wrapper.new, Plan(target.id, kwargs={"name": "item", "opts": []})
    )
    assert entrypoints._compatible(
        wrapper.new, Plan(target.id, kwargs={"name": "item", "opts": {"$ref": "v"}})
    )


def test_route_new_helper_through_existing_wrapper(box, offline):
    a = box.commit("def welcome(x): return x\n", "Base")
    b = box.commit(
        "def _greet(x): return x.upper()\ndef welcome(x): return _greet(x)\n", "Delegate"
    )
    ctx = context.collect(box.repo, a, b)
    t = next(t for t in ctx.targets if t.function == "_greet")
    options = offline({"plans": [{"target": t.id, "args": ["sample"]}]})
    plans = generate.plan([], ctx, issues=[], include_side_effects=True, **options)
    picked = next(p for p in plans if p.target == t.id and p.args == ["sample"])
    assert picked.adapter == "public" and picked.entry.endswith(":welcome")
    assert list(execute(box, ctx, [picked])) == [("sample", "SAMPLE")]
    examples = [
        entrypoints.route(
            ctx, Plan(t.id, adapter=kind, args=[{**op, "args": [arg]} for arg in ["x", "y"]]), []
        )
        for kind, op in (("sequence", {}), ("scenario", {"op": "call"}))
    ]
    assert all(example.entry == picked.entry for example in examples)
    assert list(execute(box, ctx, examples)) == [("y", "Y"), (["x", "y"], ["X", "Y"])]
    assert not entrypoints.describe(ctx.entries, {"nonexistent"})
    assert not entrypoints.route(
        ctx, replace(picked, adapter="direct", entry=None, args=[1, 2]), []
    ).entry


APP = """\
import json
class App:
    def __init__(self):
        self.count=0
    def post(self,path):
        def register(fn):
            self.action=fn
            return fn
        return register
    async def __call__(self,scope,receive,send):
        assert scope['path']=='/values'
        self.count+=1
        raw=await receive()
        value=self.action(json.loads(raw['body']))
        await send({'type':'http.response.start','status':201,'headers':[(b'x-number',str(self.count).encode())]})
        await send({'type':'http.response.body','body':b'{"value":','more_body':True})
        await send({'type':'http.response.body','body':json.dumps(value).encode()+b'}'})
def create_app():
    app=App()
    @app.post('/values')
    def save(body):
        return body['n'] + 1
    return app
"""


def test_http_factory_sends_requests_and_uses_handler_in_both_versions(box):
    a = box.commit(APP, "Server")
    b = box.commit(
        APP.replace("body['n'] + 1", "_next(body)") + "\ndef _next(body): return body['n']+2\n",
        "Delegate",
    )
    ctx = context.collect(box.repo, a, b)
    t = next(t for t in ctx.targets if t.function == "_next")
    route = next(e for e in ctx.entries if e.adapter == "http")
    req = {
        "method": "POST",
        "path": "/values",
        "json": {"n": 2},
        "select": ["status", "body.value", "headers.x-number"],
    }
    plan = Plan(t.id, adapter="http", entry=route.id, args=[req, req])
    fallback = entrypoints.route(ctx, Plan(t.id, args=[{"n": 4}]), [])
    assert fallback.adapter == "http"
    (old, new), (left, right) = execute(box, ctx, [plan, fallback])
    for data, value in ((old, 3), (new, 4)):
        assert data == [
            {"status": 201, "body.value": value, "headers.x-number": str(i)} for i in (1, 2)
        ]
    assert left == {"status": 201, "body": {"value": 5}}
    assert right == {"status": 201, "body": {"value": 6}}
    for change in [
        {"entry": "http:bad.py:factory"},
        {"args": [{**req, "path": "//example.test/values"}]},
        {"args": [{**req, "method": "DELETE"}]},
        {"args": [{**req, "body": "second"}]},
        {"args": [{**req, "path": "/not-a-route"}]},
        {"adapter": "cli", "entry": "cli:../script.py", "args": ["a"]},
        {"receiver": {"args": []}},
    ]:
        p = replace(plan, **change)
        with pytest.raises(ValueError):
            adapters.render(Probe(p, p.args, {}), ctx)


def test_http_environment_exception_survives_response_selection(box):
    from aftermess.normalize import environment_error

    code = APP.replace("201", "500").replace(
        "def create_app():", "        raise FileNotFoundError('missing data')\ndef create_app():"
    )
    a = box.commit(code, "Server with missing data")
    b = box.commit(code.replace("body['n'] + 1", "body['n'] + 2"), "Adjust response")
    ctx = context.collect(box.repo, a, b)
    route = next(e for e in ctx.entries if e.adapter == "http")
    req = {"method": "POST", "path": "/values", "json": {"n": 2}, "select": ["status"]}
    plan = Plan(route.targets[0], adapter="http", entry=route.id, args=[req])
    ((left, right),) = execute(box, ctx, [plan])
    assert (
        left
        == right
        == {"status": 500, "exception": "FileNotFoundError", "message": "missing data"}
    )

    def classify(data):
        return environment_error(dict(exception=None, message=None, stdout=json.dumps(data)))

    assert classify([{"status": 201}, left]) == "文件不可用"
    assert not classify({"status": 500, "body": left})
    assert not classify({**left, "exception": "ValueError"})


def test_command_shares_scratch_files_and_preserves_failed_output(box):
    from aftermess.normalize import unavailable

    code = """\
import sys
from pathlib import Path
def main():
    print("start")
    if not Path(sys.argv[1]).exists():
        raise FileNotFoundError("missing item")
    print(Path(sys.argv[1]).read_text())
if __name__=="__main__":
    main()
"""
    old = box.commit(code, "Initial")
    new = box.commit(code.replace(".read_text()", ".read_text().upper()"), "Revised")
    ctx = context.collect(box.repo, old, new)
    entry = next(e for e in ctx.entries if e.adapter == "cli")
    write = {"op": "write", "path": "items.txt", "text": "sample"}
    run = {"op": "cli", "entry": entry.id, "args": [{"$strpath": "items.txt"}]}
    plan = Plan(
        entry.targets[0],
        adapter="scenario",
        args=[write, run, {"op": "delete", "path": "items.txt"}, run],
    )
    ((before, after),) = execute(box, ctx, [plan])
    assert before[0]["stdout"] == "start\nsample\n"
    assert after[0]["stdout"] == "start\nSAMPLE\n"
    for response in [before[1], after[1]]:
        assert response["exit_code"] == 1 and response["stdout"] == "start\n"
        assert "FileNotFoundError" in response["stderr"]
    from aftermess.schema import Pair

    def raw(data):
        return dict(
            stdout=json.dumps(data), message=None, exception=None, exit_code=0, timeout=False
        )

    left, right = [raw(before)] * 2, [raw(after)] * 2
    p = Pair("p", left, right, True, "changed", False, "", "")
    assert unavailable(p).startswith("无法评估")
