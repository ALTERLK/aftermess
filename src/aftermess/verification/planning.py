"""Validate grounded hypotheses and executable files independently of the provider."""

import ast
import io
import tokenize
from dataclasses import dataclass
from pathlib import PurePosixPath


def hypotheses(answer, explanation, targets, issues):
    claims = answer.get("claims")
    if not isinstance(claims, list):
        raise ValueError("缺少修复承诺列表")
    cores, gaps = [], []
    seen = set()
    for number, claim in enumerate(claims, 1):
        quote = claim.get("quote") if isinstance(claim, dict) else None
        if not isinstance(quote, str) or not quote.strip() or quote not in explanation:
            issues.append({"stage": "quote", "index": number, "error": "说明中没有对应原文"})
            continue
        adjacent = claim.get("gaps")
        cases = [claim.get("core")] + (adjacent[:4] if isinstance(adjacent, list) else [])
        for index, case in enumerate(cases):
            if not (
                isinstance(case, dict)
                and all(
                    isinstance(case.get(k), str) and case[k].strip()
                    for k in ("file", "scenario", "expected")
                )
                and case["file"] in targets
            ):
                issues.append(
                    {"stage": "hypothesis", "index": number, "error": "缺少具体场景或目标"}
                )
                if index == 0:
                    break
                continue
            key = (quote, case["file"], case["scenario"])
            if key in seen:
                if index == 0:
                    break
                continue
            seen.add(key)
            (gaps if index else cores).append(
                {
                    "claim": number,
                    "quote": quote,
                    "kind": "gap" if index else "core",
                    **{k: case[k] for k in ("file", "scenario", "expected")},
                }
            )
    if claims and not cores:
        raise ValueError("没有可用的核心假设")
    ordered = cores + gaps
    if len(ordered) > 6:
        issues.append({"stage": "limit", "omitted": len(ordered) - 6})
    return [dict(item, id=f"p{i:03}") for i, item in enumerate(ordered[:6], 1)]


@dataclass(frozen=True)
class TestFile:
    path: str
    name: str
    source: str
    stubs: tuple[str, ...]
    assertions: tuple[int, ...]

    @property
    def node(self):
        return f"{self.path}::{self.name}"


def _validate_stubs(tree, stubs):
    if not isinstance(stubs, list) or not all(
        isinstance(name, str) and all(p.isidentifier() for p in name.split(".")) for name in stubs
    ):
        raise ValueError("无效的替身声明")
    functions = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    installed = set()

    def replacement(node):
        if isinstance(node, ast.Call):
            node = node.func
        return isinstance(node, ast.Lambda) or isinstance(node, ast.Name) and node.id in functions

    for item in ast.walk(tree):
        if (
            isinstance(item, ast.ImportFrom)
            and (
                (item.module or "").startswith("unittest.mock")
                or item.module == "unittest"
                and any(n.name == "mock" for n in item.names)
            )
            or isinstance(item, ast.Import)
            and any(n.name.startswith("unittest.mock") for n in item.names)
        ):
            raise ValueError("不能替换已有的模块或实现，请用真实对象和可观察的输出")
        if not stubs and isinstance(item, ast.ClassDef):
            raise ValueError("请使用已有项目类型，不要在测试中重建类型")
        if isinstance(item, ast.Assign) and any(isinstance(t, ast.Attribute) for t in item.targets):
            if replacement(item.value) and not stubs:
                raise ValueError("不能用测试函数替换项目实现")
        if isinstance(item, ast.Call):
            name = ast.unparse(item.func)
            if name.startswith(("unittest.mock.", "mocker.")):
                raise ValueError("不能替换项目对象")
            if name.split(".")[-1] == "setattr" and item.args and replacement(item.args[-1]):
                raise ValueError("只能更改输入状态，不得替换项目方法")
            if name in {"exec", "eval", "sys.settrace", "sys.setprofile", "os.system"}:
                raise ValueError("不允许动态执行或修改观测")
            if name.endswith(".setitem") and len(item.args) > 1:
                if ast.unparse(item.args[0]) in {"sys.modules", "modules"}:
                    key = item.args[1]
                    if not isinstance(key, ast.Constant) or key.value not in stubs:
                        raise ValueError("未声明的模块替身")
                    installed.add(key.value)
        if isinstance(item, ast.Subscript) and isinstance(item.ctx, (ast.Store, ast.Del)):
            if ast.unparse(item.value) in {"sys.modules", "modules"}:
                raise ValueError("请用临时夹具安装已声明的模块替身")
    if installed != set(stubs):
        raise ValueError("替身声明必须与实际安装的模块一致")


def parse_test(answer, hypothesis, directory):
    text = answer.get("source")
    stubs = answer.get("stubs", [])
    if not isinstance(text, str) or not text.strip():
        raise ValueError("没有测试源文件")
    tree = ast.parse(text)
    _validate_stubs(tree, stubs)
    tests = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
    ]
    if len(tests) != 1:
        raise ValueError("每个文件需要一个顶层测试函数")
    comments = {
        token.start[0]: token.string
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type == tokenize.COMMENT
    }
    assertions = []
    quote = " ".join(hypothesis["quote"].split())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        if not any(
            quote in " ".join(comments.get(n, "").split())
            for n in range(node.lineno - 1, node.end_lineno + 1)
        ):
            raise ValueError(f"第 {node.lineno} 行断言旁缺少说明原句")
        if not any(isinstance(n, ast.Name) for n in ast.walk(node.test)):
            raise ValueError("断言必须检查实际行为")
        if tests[0].lineno <= node.lineno <= tests[0].end_lineno:
            assertions.extend(range(node.lineno, node.end_lineno + 1))
    if not assertions:
        raise ValueError("测试函数中缺少断言")
    path = PurePosixPath(directory) / f"test_aftermess_{hypothesis['id']}.py"
    return TestFile(path.as_posix(), tests[0].name, text, tuple(stubs), tuple(assertions))
