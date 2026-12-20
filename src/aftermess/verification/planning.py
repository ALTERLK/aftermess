"""Validate grounded hypotheses and executable files independently of the provider."""

import ast
import io
import re
import tokenize
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import substitutions

_QUOTES = str.maketrans({**dict.fromkeys("“”„‟«»「」『』＂", '"'), **dict.fromkeys("‘’‚‛＇", "'")})
_PREFIX = re.compile(r"(?m)^[ \t]*(?:#{1,6}|[-+*>]|\d+[.)])[ \t]+")
_FORMAT = re.compile(
    r"(?<!\\)(?P<tag>`{1,3}|\*{1,3}|~~|(?<!\w)_{1,3})(?=\S)"
    r".+?(?<=\S)(?P=tag)(?![A-Za-z0-9_])",
    re.DOTALL,
)
_LINK = re.compile(r"(?<!\\)\[([^\]\n]+)\]\([^()\n]+\)")


def _plain(text):
    """Keep original positions while removing layout, not identifiers or operators."""
    hidden = set()
    wrappers = []
    for match in _PREFIX.finditer(text):
        hidden.update(range(*match.span()))
    for pattern, group in ((_FORMAT, None), (_LINK, 1)):
        for match in pattern.finditer(text):
            lo, hi = match.span()
            if group:
                left, right = match.span(group)
            else:
                width = len(match["tag"])
                left, right = lo + width, hi - width
            hidden.update(range(lo, left))
            hidden.update(range(right, hi))
            wrappers.append((lo, left, right, hi))

    chars, positions = [], []
    for i, c in enumerate(text.translate(_QUOTES)):
        if i in hidden:
            continue
        if c.isspace():
            if not chars or chars[-1] == " ":
                continue
            c = " "
        chars.append(c)
        positions.append(i)
    return "".join(chars).rstrip(), positions, wrappers


def quote_span(text, quote):
    """Return a contiguous span of the actual explanation, never a paraphrase."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    if quote in text:
        return quote
    needle, _, _ = _plain(quote)
    if not needle:
        return None
    plain, positions, wrappers = _plain(text)
    start = plain.find(needle)
    if start < 0:
        return None
    lo, hi = positions[start], positions[start + len(needle) - 1] + 1
    for first, left, right, last in wrappers:
        if lo <= left and right <= hi:
            lo, hi = min(first, lo), max(last, hi)
    return text[lo:hi]


def _contrast(core, gap, quote):
    cue, dimension = gap.get("cue"), gap.get("dimension")
    before, after = core.get("input"), gap.get("input")
    if not all(isinstance(v, str) and v.strip() for v in (cue, dimension, before, after)):
        return None
    # Case and whitespace are themselves meaningful input differences.
    cue = quote_span(quote, cue)
    if cue is None or before == after:
        return None
    return {"cue": cue, "dimension": dimension, "core_input": before, "input": after}


def expand_compact(answer):
    """Restore the common validation schema without inventing inputs or quotes."""
    claims = answer.get("claims")
    if not isinstance(claims, list):
        raise ValueError("缺少修复承诺列表")

    def scene(entry, file):
        return {
            "file": file,
            "input": entry.get("input"),
            "scenario": entry.get("input"),
            "expected": entry.get("expected"),
        }

    expanded = []
    for claim in claims:
        if not isinstance(claim, dict):
            raise ValueError("紧凑承诺格式错误")
        file = claim.get("file")
        gap = claim.get("gap")
        gaps = []
        if isinstance(gap, dict):
            gaps.append(
                {**scene(gap, file), "cue": gap.get("cue"), "dimension": gap.get("dimension")}
            )
        expanded.append({"quote": claim.get("quote"), "core": scene(claim, file), "gaps": gaps})
    return {"claims": expanded}


def hypotheses(answer, explanation, targets, issues):
    claims = answer.get("claims")
    if not isinstance(claims, list):
        raise ValueError("缺少修复承诺列表")
    cores, gaps = [], []
    seen = set()
    for number, claim in enumerate(claims, 1):
        proposed = claim.get("quote") if isinstance(claim, dict) else None
        quote = quote_span(explanation, proposed)
        if quote is None:
            issues.append({"stage": "quote", "index": number, "error": "说明中没有对应原文"})
            continue
        if quote != proposed:
            issues.append({"stage": "grounding", "index": number, "normalized": True})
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
    preconditions: tuple[int, ...] = ()

    @property
    def node(self):
        return f"{self.path}::{self.name}"


def _state_checks(function):
    """Recognize unmarked state checks before a later action on the same object."""

    def reads(expr):
        return {
            obj.value.id
            for obj in ast.walk(expr)
            if isinstance(obj, ast.Attribute) and isinstance(obj.value, ast.Name)
        }

    # Look only in a single, straight-line block. Reading an attribute is not
    # evidence that a later operation on its owner was exercised.
    checks = set()
    actions = set()
    for stmt in reversed(function.body):
        if isinstance(stmt, ast.Assert):
            names = reads(stmt.test)
            if names & actions and not any(isinstance(n, ast.Call) for n in ast.walk(stmt.test)):
                yield stmt.lineno
            checks.update(names)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, (ast.Call, ast.Await)):
            actions.update(reads(stmt.value) & checks)
        else:
            checks.clear()
            actions.clear()


def failed_precondition(test, run):
    """Only a failure in the generated assertion itself is a setup failure."""
    frames = run.get("frames") or []
    return bool(
        run.get("exception") == "AssertionError"
        and frames
        and frames[-1]["file"] == test.path
        and frames[-1]["line"] in test.preconditions
    )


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
    assertions, preconditions = [], []
    initial = set(_state_checks(tests[0]))
    lines = text.splitlines()
    quote = " ".join(hypothesis["quote"].split())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        start = node.lineno
        while start > 1 and lines[start - 2].lstrip().startswith("#"):
            start -= 1
        notes = [
            comments[n].lstrip("# ").strip()
            for n in range(start, node.end_lineno + 1)
            if n in comments
        ]
        if quote_span(" ".join(notes), quote) is None:
            raise ValueError(f"第 {node.lineno} 行断言旁缺少说明原句")
        if not any(isinstance(n, ast.Name) for n in ast.walk(node.test)):
            raise ValueError("断言必须检查实际行为")
        if tests[0].lineno <= node.lineno <= tests[0].end_lineno:
            marked = any(note.lower().startswith("precondition:") for note in notes)
            direct = any(note.lower().startswith("behavior:") for note in notes)
            setup = marked or (node.lineno in initial and not direct)
            (preconditions if setup else assertions).extend(range(node.lineno, node.end_lineno + 1))
    if not assertions:
        raise ValueError("测试函数中缺少断言，至少需要一条对承诺行为的断言")
    path = PurePosixPath(directory) / f"test_aftermess_{hypothesis['id']}.py"
    return TestFile(
        path.as_posix(), tests[0].name, text, tuple(stubs), tuple(assertions), tuple(preconditions)
    )
