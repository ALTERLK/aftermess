import json
from dataclasses import replace

import pytest

from aftermess import branches, context, generate, model, mutate
from aftermess.schema import CallSite, Claim, Context, Definition, Target

PROMISE = Claim("f1", "Handles escaped input.", "fix", "t2", "records", "no error")
ENTRY = Definition("mod.py", 1, "open_row(x)", "def open_row(x):\n    return decode(x)")
HELPER = Definition("mod.py", 4, "decode(x)", "def decode(x):\n    return x.split('|')[0]")
CTX = Context(
    "before",
    "after",
    "",
    (
        Target("t1", "open_row", replace(ENTRY, source="def open_row(x): return x"), ENTRY),
        Target("t2", "decode", None, HELPER, (CallSite("after", "mod.py", 2, "decode(x)"),)),
        Target("t3", "other", None, replace(HELPER, line=8)),
    ),
)
ROW = {
    "target": "t1",
    "claim_id": "f1",
    "decision": {"target": "t2", "quote": "x.split('|')"},
    "args": ["a\\|b"],
    "check": {"op": "no_error"},
}


def test_branch_task_reuses_base_cache_and_can_reach_a_caller(offline, monkeypatch):
    daily = [{"target": t.id, "args": [v]} for t in CTX.targets for v in ("a", "b")]
    seed = {
        "claim_id": "f1",
        "args": ["c"],
        "check": {"op": "no_error"},
        "mutations": [{"path": "args[0]", "op": "quote"}],
    }
    base = {"plans": [*daily, seed, {**seed, "args": ["d"], "mutations": []}]}
    opts = offline(base, {"plans": [ROW]}, {"plans": [ROW]})
    plans = generate.plan([PROMISE], CTX, include_side_effects=True, **opts)
    branch = plans[-1]
    assert (branch.claim_id, branch.target, branch.decision) == ("f1", "t1", "x.split('|')")
    assert branch.origin == "branch:t2"
    messages = opts["provider"].call_args.args[2]["messages"]
    payload = json.loads(messages[1]["content"])
    assert payload["claims"][0]["entries"] == ["t2", "t1"]
    assert "other" not in messages[1]["content"]
    assert messages[0]["content"] == model.prompt("generate_branches")
    assert generate.plan([PROMISE], CTX, include_side_effects=True, **opts) == plans
    assert opts["provider"].call_count == 2
    original = model.prompt
    monkeypatch.setattr(
        model, "prompt", lambda key: original(key) + ("\n" if key == "generate_branches" else "")
    )
    assert generate.plan([PROMISE], CTX, include_side_effects=True, **opts) == plans
    assert opts["provider"].call_count == 3
    assert opts["provider"].call_args.args[2]["messages"][0]["content"].endswith("\n")


@pytest.mark.parametrize(
    "bad",
    [
        {"decision": {"target": "t2", "quote": "made up"}},
        {"decision": {"target": "t3", "quote": "x.split('|')"}},
        {"target": "t3"},
        {"claim_id": "unrelated"},
        {"decision": None},
        {"adapter": "code"},
        {"code": "pass"},
    ],
)
def test_branch_data_is_whitelisted_and_bound_to_source(offline, bad):
    opts = offline({"plans": [{**ROW, **bad}, ROW]})
    issues = []
    (plan,) = branches.plan(CTX, [PROMISE], issues=issues, **opts)
    assert plan.target == "t1" and len(issues) == 1 and issues[0]["stage"] == "branch"
    with pytest.raises(ValueError):
        list(branches.plan(CTX, [PROMISE], issues=None, **opts))
    opts["provider"].assert_called_once()


def test_dispatch_table_and_shared_implementation_keep_all_legacy_entries():
    impl = Definition("mod.py", 1, "put(x)", "def put(x): emit(tags.CHANGE,x)")
    table = Definition(
        "mod.py", 4, "setup(self)", "def setup(self): self.map={tags.CHANGE:self.process}"
    )
    handler = Definition(
        "mod.py", 8, "process(self,x)", "def process(self,x): return x.get('value')"
    )
    ctx = Context(
        "a",
        "b",
        "",
        (
            Target("t1", "put", ENTRY, impl),
            Target("t2", "View.process", None, handler),
            Target("t3", "View.setup", None, table),
            Target("t4", "_put", ENTRY, impl),
        ),
    )
    (payload,) = branches.requests(ctx, [PROMISE])
    assert set(payload["claims"][0]["entries"]) == {"t1", "t2", "t4"}
    assert not list(branches.requests(ctx, []))


def test_line_predicate_is_exercised_through_the_original_caller(box, offline):
    (box.repo / "client.py").write_text(
        "from sample import parse\nparse({'body':'start a\\nstop b','count':2})\n", encoding="utf-8"
    )
    box.git("add", "client.py")
    old = box.commit("def parse(payload): return payload['body']\n", "Before")
    new = box.commit(
        """\
def parse(payload):
    return scan(payload['body'])
def scan(document):
    return [read(row) for row in document.splitlines()]
def read(row):
    if row.startswith('signal'):
        return 'active'
    return row
""",
        "After",
    )
    ctx = context.collect(box.repo, old, new)
    ids = {t.function: t.id for t in ctx.targets}
    data = {
        **ROW,
        "target": ids["read"],
        "args": ["signal arg"],
        "decision": {"target": ids["read"], "quote": "row.startswith('signal')"},
    }
    examples = list(
        branches.plan(
            ctx, [replace(PROMISE, target=ids["scan"])], issues=None, **offline({"plans": [data]})
        )
    )
    assert [p.target for p in examples] == [ids["read"], ids["parse"]]
    lifted = examples[1]
    assert lifted.args == [{"body": "signal arg\nstop b", "count": 2}]
    assert ctx.replays[0].args[0]["body"] == "start a\nstop b"
    variants = mutate.expand(mutate.scenario(lifted))
    assert any(p.args[0]["body"] == "stop arg\nsignal b" for p in variants)


def test_branch_response_metadata_never_supplies_a_missing_decision(offline):
    proposal = {k: v for k, v in ROW.items() if k != "decision"}
    data = {"plans": [ROW, proposal], "decision": ROW["decision"]}
    opts = offline(data)
    issues = []
    items = list(branches.plan(CTX, [PROMISE], issues=issues, **opts))
    specific, ordinary = items
    assert specific.decision == ROW["decision"]["quote"]
    assert ordinary.origin == ordinary.decision == ""
    assert ordinary.args == specific.args and ordinary.check == specific.check
    assert [e["stage"] for e in issues] == ["envelope", "branch"]
    with pytest.raises(ValueError, match="plans list"):
        list(branches.plan(CTX, [PROMISE], issues=None, **opts))
