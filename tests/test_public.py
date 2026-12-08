import json
from dataclasses import replace

import pytest

from aftermess import adapters, context, entrypoints, generate, runner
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


def test_route_new_helper_through_existing_wrapper(box, offline):
    a = box.commit("def welcome(x): return x\n", "Base")
    b = box.commit(
        "def _greet(x): return x.upper()\ndef welcome(x): return _greet(x)\n", "Delegate"
    )
    ctx = context.collect(box.repo, a, b)
    t = next(t for t in ctx.targets if t.function == "_greet")
    options = offline({"plans": [{"target": t.id, "args": ["sample"]}]})
    plans = generate.plan([], ctx, issues=[], **options)
    picked = next(p for p in plans if p.target == t.id and p.args == ["sample"])
    assert picked.adapter == "public" and picked.entry.endswith(":welcome")
    assert list(execute(box, ctx, [picked])) == [("sample", "SAMPLE")]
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
