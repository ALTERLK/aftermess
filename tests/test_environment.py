import ast
import json
import os
import tempfile
from dataclasses import replace

import pytest

from aftermess import adapters, context, environment, pipeline, runner
from aftermess.normalize import normalize
from aftermess.schema import Check, Claim, Pair, Plan, Probe


def test_static_reads_and_settings():
    found = environment.reads(
        ast.parse("""
import os as system
from os import getenv as read, environ as values
from my_settings import BaseSettings as Base
PREFIX = 'SHOP_'
mapping = system.environ
class Service(Base):
    model_config = SettingsConfigDict(env_prefix='shop_')
    token: str = ''
    threads: int = 4
    enabled: bool
    others: list[str]
    api: str = Field(validation_alias='SPECIAL_API_KEY')

a = read(PREFIX + 'SECRET', 'sensitive-default')
b = mapping.get(f'{PREFIX}MODE', 'test')
c = int(values['PORT'])
d = system.getenv(key="EXPLICIT")
if 'OPTION' in system.environ:
    pass
system.environ['WRITE'] = 'a'
read(user_input)
read("PYTHONHOME")
read("AFTERMESS_API_KEY")
""")
    )
    assert found == {
        "SHOP_SECRET": environment.PLACEHOLDER,
        "SHOP_MODE": "test",
        "PORT": "0",
        "SHOP_TOKEN": environment.PLACEHOLDER,
        "SHOP_THREADS": "4",
        "SHOP_ENABLED": "0",
        "SHOP_OTHERS": "[]",
        "SPECIAL_API_KEY": environment.PLACEHOLDER,
        "OPTION": environment.PLACEHOLDER,
        "EXPLICIT": environment.PLACEHOLDER,
    }


def test_root_data_real_stdout_and_fresh_environment(box, monkeypatch):
    (box.repo / "data.txt").write_bytes(b"v1")
    box.git("add", "data.txt")
    text = """\
import os, sys
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")
def api():
    sys.stdout.buffer.write(b"imported")
    file = Path("data.txt")
    original = file.read_text()
    file.write_text("dirty")
    return [original,os.environ["PASSWORD"],os.getenv("ABSENT"),Path.cwd()==Path(__file__).parent]
"""
    a = box.commit(text, "First")
    (box.repo / "data.txt").write_bytes(b"v2")
    box.git("add", "data.txt")
    b = box.commit(text.replace("ABSENT", "OTHER_SECRET"), "Second")
    monkeypatch.setenv("PASSWORD", "must-not-escape")
    ctx = context.collect(box.repo, a, b)
    plan = Plan(target=ctx.targets[0].id)
    path = box.root / "test.py"
    path.write_text(adapters.render(Probe(plan, [], {}), ctx), encoding="utf-8")
    (pair,) = runner.run_pair(box.repo, a, b, [path])
    for key, group in [("v1", pair.old), ("v2", pair.new)]:
        for run in group:
            assert run["exit_code"] == 0, run
            assert json.loads(run["stdout"]) == [
                key,
                environment.PLACEHOLDER,
                environment.PLACEHOLDER,
                True,
            ]
    assert (box.repo / "data.txt").read_bytes() == b"v2"


def result(kind, message):
    return dict(
        stdout="", message=message, exception=kind, exit_code=int(bool(kind)), timeout=False
    )


@pytest.mark.parametrize(
    "kind,message,reason",
    [
        ("FileNotFoundError", "root/file", "文件不可用"),
        ("OSError", "libexample.so: cannot open shared object file", "缺少系统库"),
        ("OSError", "[WinError 126] The specified module could not be found", "缺少系统库"),
        ("ImportError", "Nested local functions cannot be imported directly", "调用入口不可用"),
        ("ImportError", "no module", "导入失败"),
        ("ModuleNotFoundError", "no dependency", "导入失败"),
        ("MissingAPIKeyError", "empty", "缺少配置"),
        ("KeyError", "'APP_API_KEY'", "缺少配置"),
        ("RuntimeError", "Missing environment variable", "缺少配置"),
        ("TypeError", "read() got an unexpected keyword argument 'a'", "调用签名不匹配"),
        ("TypeError", "read() missing 1 required keyword-only argument: 'a'", "调用签名不匹配"),
        ("TypeError", "read() takes 1 positional argument but 2 were given", "调用签名不匹配"),
    ],
)
def test_shared_environment_failure_not_a_failed_fix(kind, message, reason):
    left = result(kind, message)
    right = result(kind, message.replace("root", "tmp"))
    pair = Pair(
        "p.py",
        python_executable="",
        python_version="",
        **runner.summarize([left, right], [left, right]),
    )
    log = pipeline.Diagnostics()
    claim = Claim("a", "Works", "fix", "t", "input", "runs")
    p = Plan("t", claim_id="a", check=Check("no_error"))
    assert not pipeline.review(
        [Probe(p, [], {})], [pair], {"t": "lib.py:f"}, [claim], (), diagnostics=log
    )
    assert not log.unstable and not log.unavailable
    status = (
        "未覆盖" if reason in {"文件不可用", "调用签名不匹配", "调用入口不可用"} else "无法评估"
    )
    assert log.status == status and reason in log.reason
    assert log.as_dict()["unevaluable_count"] == 1
    assert log.unevaluable[0]["reason"] == "无法评估：" + reason
    other = result("ValueError", "business rule")
    assert normalize(replace(pair, old=[other, other], new=[right, right]), claim)


@pytest.mark.parametrize(
    "kind,message",
    [
        ("KeyError", "row"),
        ("ValueError", "invalid input"),
        ("TypeError", "incompatible data"),
        ("RuntimeError", "broken"),
    ],
)
def test_business_failures_survive(kind, message):
    run = result(kind, message)
    pair = Pair(
        "p.py", python_executable="", python_version="", **runner.summarize([run] * 2, [run] * 2)
    )
    assert normalize(pair, None)


def test_command_parser_usage_is_not_a_failed_fix():
    from aftermess.normalize import environment_error

    def failure(code, stderr):
        payload = {"stdout": "", "stderr": stderr, "exit_code": code}
        return environment_error({**result(None, None), "stdout": json.dumps([payload])})

    bad = "usage: example [-h] item\nexample: error: argument item: invalid choice: ''"
    assert failure(2, bad) == "调用签名不匹配"
    assert (
        failure(2, "usage: writer file\nwriter: error: the following arguments are required: file")
        == "调用签名不匹配"
    )
    assert failure(2, "usage: writer file\nwriter: error: file not valid") == ""
    assert failure(0, bad) == ""


def test_standalone_initializers_do_not_override_reads_in_other_programs(box):
    helper = """\
import os
os.environ.setdefault("BANNER", "muted")
os.environ.setdefault("ONLY_WRITTEN", "1")
"""
    settings = """\
from os import environ as opts
def get_flag(name, default=""):
    return opts.get(name, default).strip()
def get_required(name):
    return opts[name]
display = get_flag("BANNER")
size = get_flag(default="4",name="SIZE")
secret = get_required("AUTH_TOKEN")
"""
    assert environment.reads(ast.parse(helper)) == {}
    assert environment.reads(ast.parse(settings)) == {
        "BANNER": "",
        "SIZE": "4",
        "AUTH_TOKEN": environment.PLACEHOLDER,
    }
    (box.repo / "a.py").write_text(helper, encoding="utf8")
    box.git("add", "a.py")
    box.commit(settings, "Settings and independent utilities")
    defaults = environment.placeholders(box.repo)
    assert defaults["BANNER"] == "" and "ONLY_WRITTEN" not in defaults


def test_setdefault_used_as_a_value_is_a_read():
    tree = ast.parse("from os import environ\nvalue=environ.setdefault('LIMIT', '3')")
    assert environment.reads(tree) == {"LIMIT": "3"}


def test_typed_quota_defaults_do_not_become_secret_strings():
    tree = ast.parse("""
import os
from settings import BaseSettings
class Options(BaseSettings):
    key_limit: int = 256
    auth_timeout: float | None = 1.25
    token_count: Optional[int]
    password_enabled: bool = False
    user_secret: int = 12345
    auth_key: str = "private-default"
n = int(os.environ.get("TOKEN_SIZE", "64"))
m = int(os.environ["OPTIONS_TOKEN"])
""")
    assert environment.reads(tree) == {
        "KEY_LIMIT": "256",
        "AUTH_TIMEOUT": "1.25",
        "TOKEN_COUNT": "0",
        "PASSWORD_ENABLED": "False",
        "USER_SECRET": "0",
        "AUTH_KEY": environment.PLACEHOLDER,
        "TOKEN_SIZE": "64",
        "OPTIONS_TOKEN": "0",
    }


def test_temporary_folder_behind_a_link(box, monkeypatch):
    """TEMP can be a link, or a short Windows path such as RUNNER~1."""
    real, link = box.root / "real", box.root / "link"
    real.mkdir()
    if os.name == "nt":
        _winapi = pytest.importorskip("_winapi")
        _winapi.CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(link))
    monkeypatch.delenv("PASSWORD", raising=False)
    text = 'import os\ndef api():\n    return os.environ["PASSWORD"]\n'
    a = box.commit(text, "First")
    b = box.commit(text.replace("return", "return 1 and"), "Second")
    ctx = context.collect(box.repo, a, b)
    path = box.root / "test.py"
    path.write_text(
        adapters.render(Probe(Plan(target=ctx.targets[0].id), [], {}), ctx), encoding="utf-8"
    )
    (pair,) = runner.run_pair(box.repo, a, b, [path])
    for run in pair.old + pair.new:
        assert run["exit_code"] == 0, run
