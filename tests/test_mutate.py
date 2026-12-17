import pytest

from aftermess.mutate import expand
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
        ("args[3]", "upper"),
        ("args[0].missing", "nest"),
        ("args[1][0]", "nest"),
        ("kwargs.missing", "lower"),
        ("args[1]", "space"),
        ("args[0]", "invent"),
    ],
)
def test_invalid_mutations_are_explicit(path, operation):
    with pytest.raises(ValueError):
        expand(Plan(target="t1", args=["text", 42], mutations=(Mutation(path, operation),)))
