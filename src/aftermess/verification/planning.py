"""Validate grounded hypotheses and executable files independently of the provider."""

import ast
import io
import tokenize
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import substitutions


def _contrast(core, gap, quote):
    cue, dimension = gap.get("cue"), gap.get("dimension")
    before, after = core.get("input"), gap.get("input")
    if not all(isinstance(v, str) and v.strip() for v in (cue, dimension, before, after)):
        return None
    # Case and whitespace are themselves meaningful input differences.
    if cue not in quote or before == after:
        return None
    return {"cue": cue, "dimension": dimension, "core_input": before, "input": after}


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
            details = {"input": case["input"]} if isinstance(case.get("input"), str) else {}
            if index:
                details = _contrast(cases[0], case, quote)
                if not details:
                    issues.append(
                        {
                            "stage": "contrast",
                            "index": number,
                            "gap": index,
                            "error": "缺少原文依据或与核心情况不同的具体输入",
                        }
                    )
                    continue
            key = (quote, case["file"], details.get("input", case["scenario"]))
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
                    **details,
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


def parse_test(answer, hypothesis, directory, protected=()):
    text = answer.get("source")
    stubs = answer.get("stubs", [])
    if not isinstance(text, str) or not text.strip():
        raise ValueError("没有测试源文件")
    tree = ast.parse(text)
    stubs = substitutions.validate(tree, stubs, protected)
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
