import pytest

from aftermess.mutate import containers, expand, scenario
from aftermess.schema import Mutation, Plan, parse_plans


def test_expansion_is_ordered_deduplicated_and_changes_one_value_at_a_time():
    data = {
        "target": "t1",
        "args": [{"text": "Ab"}],
        "kwargs": {"terms": ["a", "b"]},
        "mutations": [
            {"op": op, "path": "args[0].text"}
            for op in ("space", "quote", "lower", "upper", "escape", "lower")
        ]
        + [{"op": "nest", "path": "kwargs.terms[1]"}],
    }
    (plan,) = parse_plans({"plans": [data]})
    probes = expand(plan)
    assert [p.args[0]["text"] for p in probes] == ["Ab", " Ab ", '"Ab"', "ab", "AB", "Ab"]
    assert all(p.kwargs == {"terms": ["a", "b"]} for p in probes[:-1])
    assert probes[-1].kwargs == {"terms": ["a", {"details": "b"}]}
    assert probes[0].mutation is None and probes[-1].mutation == plan.mutations[-1]
    assert probes == expand(plan)
    probes[0].args[0]["text"] = "edited"
    probes[1].kwargs["terms"].clear()
    assert probes[-1].args == plan.args == [{"text": "Ab"}]
    assert probes[0].kwargs == plan.kwargs == {"terms": ["a", "b"]}


@pytest.mark.parametrize(
    "command,quoted",
    [
        (r"C:\Dev Tools\python.exe -m pytest", r'"C:\Dev Tools\python.exe" -m pytest'),
        (r"C:\Dev Tools\build.CMD echo", r'"C:\Dev Tools\build.CMD" echo'),
        (r"C:\run.bat", r'"C:\run.bat"'),
        (r"C:\bin.exe.more\run.com /x", r'"C:\bin.exe.more\run.com" /x'),
        ("/opt/app data", '"/opt/app data"'),
    ],
)
def test_quote_path_preserves_command_arguments(command, quoted):
    plan = Plan(target="t1", args=[command], mutations=(Mutation("args[0]", "quote_path"),))
    assert [p.args[0] for p in expand(plan)] == [command, quoted]
    assert len(expand(Plan(target="t1", args=[quoted], mutations=plan.mutations))) == 1


def test_escape_adds_one_level_and_nest_accepts_objects():
    text = '中\\n"tab\t'
    plan = Plan(
        target="t1",
        args=[text],
        kwargs={"step": {"error": "trace"}},
        mutations=(Mutation("args[0]", "escape"), Mutation("kwargs.step", "nest")),
    )
    seed, escaped, nested = expand(plan)
    assert escaped.args == [r"中\\n\"tab\t"]
    assert nested.kwargs == {"step": {"details": {"error": "trace"}}}
    assert nested.args == seed.args == [text]
    assert escaped.kwargs == seed.kwargs == plan.kwargs


@pytest.mark.parametrize(
    "path,operation",
    [
        ("args[-1]", "upper"),
        ("args[1]", "space"),
        ("args[0]", "invent"),
    ],
)
def test_invalid_mutations_are_explicit(path, operation):
    with pytest.raises(ValueError):
        expand(Plan(target="t1", args=["text", 42], mutations=(Mutation(path, operation),)))


@pytest.mark.parametrize("path", ["args[3]", "args[0].missing", "args[1][0]", "kwargs.missing"])
def test_missing_slot_drops_only_that_variant(path):
    good = Mutation("args[0]", "upper")
    plan = Plan(target="t1", args=["text", 42], mutations=(Mutation(path, "nest"), good))
    issues = []
    seed, variant = expand(plan, issues=issues)
    assert seed.args == plan.args and variant.args == ["TEXT", 42]
    assert seed.plan.mutations == variant.plan.mutations == (good,)
    assert len(issues) == 1 and issues[0]["path"] == path
    assert len(plan.mutations) == 2


def test_sequence_changes_matching_slots_including_repeats_and_later_steps():
    steps = [
        {"args": ["put", {"line": "alpha -i one"}], "repeat": 3},
        {"args": ["skip"]},
        {"args": ["put", {"line": "alpha -o two"}]},
    ]
    plan = Plan(
        target="t1",
        adapter="sequence",
        args=steps,
        mutations=(Mutation("args[2].args[1].line", "spaced_path"),),
    )
    seed, variant = expand(plan)
    assert seed.args == steps and variant.args[0]["repeat"] == 3
    assert variant.args[1] == steps[1]
    assert [variant.args[i]["args"][1]["line"] for i in [0, 2]] == [
        '"sample folder/alpha" -i one',
        '"sample folder/alpha" -o two',
    ]
    assert variant.args[0]["args"][0] == "put"


def test_multiline_operations_keep_line_endings_and_blank_lines():
    plan = Plan(
        target="t1",
        kwargs={"script": "  a.exe --verbose\r\n\r\nb.com two\n"},
        mutations=tuple(Mutation("kwargs.script", op) for op in ("quote_path", "space", "upper")),
    )
    seed, quoted, spaced, upper = expand(plan)
    assert quoted.kwargs["script"] == '  "a.exe" --verbose\r\n\r\n"b.com" two\n'
    assert spaced.kwargs["script"] == "   a.exe --verbose \r\n\r\n b.com two \n"
    assert upper.kwargs["script"] == seed.kwargs["script"].upper()


def test_sequence_of_multiline_values_keeps_each_argument_tail():
    values = [r"C:\bin\edit.exe -n", r'"C:\sample folder\view.exe" -s']
    steps = [{"kwargs": {"body": line + "\nnext.exe"}} for line in values]
    plan = Plan(
        target="t1",
        adapter="sequence",
        args=steps,
        mutations=(Mutation("args[0].kwargs.body", "spaced_path"),),
    )
    _, variant = expand(plan)
    assert [step["kwargs"]["body"] for step in variant.args] == [
        first + '\n"sample folder/next.exe"'
        for first in [
            r'"C:\bin\sample folder\edit.exe" -n',
            values[1],
        ]
    ]


@pytest.mark.parametrize("path", ["args[0].repeat", "args[0].args"])
def test_sequence_mutation_cannot_edit_control_data(path):
    with pytest.raises(ValueError):
        expand(
            Plan(
                target="t1",
                adapter="sequence",
                args=[{"args": ["hi"], "repeat": 2}],
                mutations=(Mutation(path, "nest"),),
            )
        )


def test_missing_sequence_step_preserves_the_original_calls():
    steps = [{"args": ["hi"], "repeat": 2}]
    missing = Mutation("args[1].kwargs.x", "nest")
    issues = []
    (seed,) = expand(
        Plan("t1", adapter="sequence", args=steps, mutations=(missing,)), issues=issues
    )
    assert seed.args == steps and seed.mutation is None and not seed.plan.mutations
    assert issues[0]["path"] == missing.path


def test_unannotated_sequences_also_get_whole_scenario_variants():
    steps = [
        {"args": ["fmt", {"text": "fmt --source 1"}], "repeat": 4},
        {"args": ["fmt", {"text": "fmt --sink 2"}]},
    ]
    seed = Plan("a", adapter="sequence", args=steps)
    varied = expand(scenario(seed))
    shifted = next(p for p in varied if p.mutation and p.mutation.op == "spaced_path")
    assert all(s["args"][0] == "fmt" for s in shifted.args)
    assert [s["args"][1]["text"] for s in shifted.args] == [
        '"sample folder/fmt" --source 1',
        '"sample folder/fmt" --sink 2',
    ]
    assert seed.args == steps and not seed.mutations


def test_serialized_examples_can_cross_one_container_boundary():
    p = Plan("t1", args=['{"x":"ab"}', "word"], kwargs={"value": '[{"id": 4}]'})
    wrapped, unwrapped, outer, inner = containers(p)
    assert wrapped.args == ['[{"x":"ab"}]', "word"]
    assert unwrapped.args == ["ab", "word"]
    assert outer.kwargs == {"value": '[[{"id": 4}]]'}
    assert inner.kwargs == {"value": '{"id": 4}'}
    assert wrapped.kwargs == p.kwargs and inner.args == p.args
    assert not list(containers(Plan("t1", args=["not a message", "{bad", "", "[]"])))


def test_high_byte_variants_cover_each_header_and_keep_the_original_requests():
    from aftermess.mutate import header_variants

    before = {
        "method": "PUT",
        "path": "/process",
        "headers": {"Locale": "en", "x-Id": "abc", "Empty": ""},
    }
    next_request = {"method": "GET", "path": "/status", "headers": {"locale": "en", "Skip": "é"}}
    plan = Plan("t", adapter="http", claim_id="q", args=[before, before])
    scene = Plan(
        "u",
        adapter="scenario",
        args=[{"op": "mkdir", "path": "docs"}, {"op": "http", "request": next_request}],
    )
    rows = list(header_variants([plan, scene]))
    assert [r.origin for r in rows] == [
        "header:locale",
        "header:x-id",
        "header:empty",
        "header:locale",
    ]
    assert all(r.check is None and r.claim_id is None for r in rows)
    for row, name in zip(rows[:3], before["headers"], strict=True):
        new = row.args[0]["headers"]
        assert new == {**before["headers"], name: before["headers"][name] + "é"}
        assert row.args[1] == before
    assert rows[-1].args[1]["request"]["headers"]["locale"] == "ené"
    assert next_request["headers"]["locale"] == "en"
    assert not list(
        header_variants([Plan("x", args=[before]), Plan("t", adapter="http", args=[{}, None])])
    )


def test_multiline_neighbors_preserve_all_other_call_arguments():
    from dataclasses import replace

    from aftermess.mutate import multiline_variants

    seed = Plan(
        "v",
        args=["item", "book one"],
        kwargs={"snippet": "short text", "details": "first\nsecond"},
        observe="stdout",
        origin="replay:unchanged:screen.py",
    )
    a, b = multiline_variants([seed, replace(seed, observe="return"), replace(seed, origin="")])
    assert a.args == ["item", "book one\ncontinued"] and a.kwargs == seed.kwargs
    assert b.args == seed.args and b.kwargs == {**seed.kwargs, "snippet": "short text\ncontinued"}
    assert seed.args == ["item", "book one"] and seed.kwargs["snippet"] == "short text"
