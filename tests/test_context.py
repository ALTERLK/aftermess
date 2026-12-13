import pytest

from aftermess.context import collect


def stage(box, file, body):
    path = box.repo / file
    path.parent.mkdir(exist_ok=True, parents=True)
    if body is None:
        path.unlink()
    else:
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    box.git("add", "--", file)


def test_dependency_files_excluded_from_diff_index_and_environment(box):
    from aftermess.environment import placeholders

    excluded = [
        "build/blue/runtime.py",
        "sub/Lib/site-packages/ext.py",
        "sub/Dist-Packages/package.py",
        "client/node_modules/setup.py",
        "vendor/nested/other.py",
        ".venv/pkg/invalid.py",
    ]
    body = 'import os\ndef get(): return os.getenv("IGNORED_OPTION")\n'
    for path in excluded:
        stage(box, path, body)
    old = box.commit("def read(): return 1\n", "Start with dependencies")
    stage(box, "build/blue/pyvenv.cfg", "home = sandbox\n")
    stage(box, "build/blueprints/reader.py", body.replace("IGNORED", "PROJECT"))
    for path in excluded:
        stage(box, path, "invalid source!\n")
    new = box.commit("def read(): return 2\n", "Change sources and dependencies")
    result = collect(box.repo, old, new)
    assert not result.skipped
    assert {t.function for t in result.targets} == {"read", "get"}
    assert not any(path in result.diff for path in excluded)
    assert "blueprints/reader.py" in result.diff
    assert set(result.variables) == set(placeholders(box.repo)) == {"PROJECT_OPTION"}
    assert not any(path in result.modules[rev] for path in excluded for rev in (old, new))


def test_collects_unchanged_callers_tests_and_constructor_usage(box):
    tools = "src/pkg/tools.py"
    original = (
        "class Tool:\n"
        "    def __init__(self, source):\n"
        "        self.source = source\n"
        "    def read(self, text):\n"
        "        return text\n"
        "    def show(self):\n"
        "        return self.read('inner')\n"
    )
    stage(box, tools, original)
    stage(box, "src/pkg/__init__.py", "from .tools import Tool\n")
    stage(
        box,
        "src/pkg/app.py",
        "from .tools import Tool as Run\n"
        "def build(source):\n"
        "    tool = Run(source)\n"
        "    return tool.read('value')\n",
    )
    stage(
        box,
        "tests/test_tool.py",
        "import pkg as api\ndef test_use():\n    assert api.Tool('例子').read('x')\n",
    )
    stage(box, "src/pkg/other.py", "from other import Tool\nTool('x').read('wrong')\n")
    first = box.commit("raise RuntimeError('never import')\n", "Tools")
    stage(
        box,
        tools,
        original.replace("self, source", "self, source, store=None").replace(
            "return text", "return text.strip()"
        ),
    )
    second = box.commit("raise RuntimeError('never import')\n", "Edit methods")
    (box.repo / tools).write_bytes(b"dirty !!!")
    tree_state = box.worktrees()
    ctx = collect(box.repo, first[:10], "HEAD")
    assert (ctx.old, ctx.new, ctx.skipped) == (first, second, ())
    assert "+        return text.strip()" in ctx.diff
    assert "dirty" not in ctx.diff
    assert [t.function for t in ctx.targets] == ["Tool.__init__", "Tool.read"]
    constructor, read = ctx.targets
    assert constructor.id != read.id
    assert constructor.old.signature == "__init__(self, source)"
    assert constructor.new.signature == "__init__(self, source, store=None)"
    assert {s.revision for s in constructor.call_sites} == {first, second}
    assert {(s.file, s.line, s.expression) for s in constructor.call_sites} == {
        ("src/pkg/app.py", 3, "Run(source)")
    }
    assert {s.expression for s in constructor.tests} == {"api.Tool('例子')"}
    assert {s.expression for s in read.call_sites} == {"tool.read('value')", "self.read('inner')"}
    assert {s.expression for s in read.tests} == {"api.Tool('例子').read('x')"}
    assert (box.repo / tools).read_bytes() == b"dirty !!!"
    assert box.worktrees() == tree_state
    assert collect(box.repo, second, second).targets == ()


def test_collect_pairs_a_local_function_with_its_replacement_import(box):
    stage(box, "pkg/use.py", "def parse(x):\n    return x\nparse('a')\n")
    stage(box, "pkg/__init__.py", "from .use import parse\n")
    stage(box, "test_use.py", "from pkg import parse as p\np('b')\n")
    first = box.commit("pass\n", "Local definition")
    stage(box, "pkg/use.py", "from .core import convert as parse\nparse('a')\n")
    stage(box, "pkg/core.py", "def convert(x):\n    return x.lower()\n")
    last = box.commit("pass\n", "Share definition")
    ctx = collect(box.repo, first, last)
    target = next(t for t in ctx.targets if t.function == "parse")
    assert target.old.file == "pkg/use.py"
    assert target.new.file == "pkg/core.py"
    assert target.new.signature == "convert(x)"
    assert [s.expression for s in target.call_sites] == ["parse('a')"] * 2
    assert [s.expression for s in target.tests] == ["p('b')"] * 2


def test_collect_handles_moved_async_new_removed_and_bad_files(box):
    stage(box, "pkg/a.py", "@log\nasync def send(x: str) -> str:\n    return x\n")
    stage(box, "pkg/坏文件.py", "def valid(): pass\n")
    first = box.commit("def gone(): return 1\n", "Before")
    stage(box, "pkg/a.py", None)
    stage(box, "pkg/b.py", "@trace\nasync def send(x: str) -> str:\n    return x.strip()\n")
    stage(box, "pkg/坏文件.py", "def incomplete(\n")
    stage(box, "scripts/name with space.py", b"# coding: latin-1\ndef added(): return '\xe9'\n")
    stage(box, "demo_test.py", "def test_one(): pass\n")
    last = box.commit("pass\n", "After")
    ctx = collect(box.repo, first, last)
    assert ctx.skipped == ("pkg/坏文件.py",)
    assert len(ctx.targets) == 3
    targets = {t.function: t for t in ctx.targets}
    assert targets["gone"].new is None and targets["added"].old is None
    assert "é" in targets["added"].new.source
    moved = targets["send"]
    assert moved.old.file == "pkg/a.py" and moved.new.file == "pkg/b.py"
    assert moved.new.line == 2 and moved.new.signature == "async send(x: str) -> str"
    assert moved.new.source.startswith("@trace\n")
    assert moved.old.source.startswith("@log\n")


def test_changed_nested_functions_and_unchanged_definitions_shifted_by_an_edit(box):
    original = (
        "def outer():\n    def inner(): return 3\n    return inner()\ndef untouched(): return 4\n"
    )
    first = box.commit(original, "Nested")
    second = box.commit("# header\n" + original.replace("return 3", "return 7"), "Edit inner")
    ctx = collect(box.repo, first, second)
    assert [t.function for t in ctx.targets] == ["outer", "outer.inner"]
    assert [c.expression for c in ctx.targets[1].call_sites] == ["inner()"] * 2
    with pytest.raises(ValueError):
        collect(box.repo, first, "bad-ref")


def test_visibility_change_and_extraction_call_the_correct_binding(box, offline):
    from aftermess import adapters, generate, mutate, runner

    old = box.commit(
        "def _format(value: str): return value\ndef show(x): return _format(x)\n", "Old"
    )
    stage(box, "helpers.py", "def format(value: str): return value.upper()\n")
    new = box.commit("from helpers import format\ndef show(x): return format(x)\n", "New")
    ctx = collect(box.repo, old, new)
    assert {t.function for t in ctx.targets} == {"show", "format"}
    fmt = next(t for t in ctx.targets if t.function == "format")
    assert fmt.old.file == "sample.py" and fmt.new.file == "helpers.py"
    assert [s.expression for s in fmt.call_sites] == ["_format(x)", "format(x)"]
    opts = offline(
        {
            "plans": [
                {"target": t.id, "args": [word]}
                for t in ctx.planning_targets
                for word in ["x", "y"]
            ]
        }
    )
    plans = generate.plan([], ctx, include_side_effects=True, **opts)
    assert len(plans) == 4 and {p.target for p in plans} == {t.id for t in ctx.targets}
    probe = mutate.expand(next(p for p in plans if p.target == fmt.id))[0]
    script = box.root / "check.py"
    script.write_text(adapters.render(probe, ctx), encoding="utf-8")
    (result,) = runner.run_pair(box.repo, old, new, [script])
    assert result.old[0]["stdout"].strip() == '"x"'
    assert result.new[0]["stdout"].strip() == '"X"'


def test_ambiguous_names_and_incompatible_signatures_are_not_paired(box):
    stage(box, "second.py", "def _pick(x): return x\n")
    a = box.commit("def _pick(x): return 1\ndef _read(s): return s\n", "Old")
    stage(box, "second.py", None)
    b = box.commit("def pick(x): return 2\ndef read(x,y): return y\n", "New")
    ctx = collect(box.repo, a, b)
    assert not ctx.aliases
    assert len(ctx.targets) == 5 and all(t.old is None or t.new is None for t in ctx.targets)
