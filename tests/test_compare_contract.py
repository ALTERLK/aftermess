"""Offline input/output contract for the two review stages."""

import ast
import inspect
import json
from pathlib import Path
from textwrap import dedent

import pytest

from aftermess.compare import compare
from aftermess.normalize import normalize
from aftermess.schema import Finding, Pair, Probe, parse_claims, parse_plans

CASES = sorted((Path(__file__).parent / "fixtures" / "compare_cases").glob("*.json"))


def _placeholder(function):
    """Only skip a bare placeholder. An unfinished branch in real code should fail."""
    node = ast.parse(dedent(inspect.getsource(function))).body[0]
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    if len(body) != 1 or not isinstance(body[0], ast.Raise):
        return False
    exc = body[0].exc
    name = exc.func if isinstance(exc, ast.Call) else exc
    return isinstance(name, ast.Name) and name.id == "NotImplementedError"


def _read(path):
    data = json.loads(path.read_bytes())
    claims = parse_claims({"claims": [data["claim"]] if data["claim"] else []})
    (plan,) = parse_plans({"plans": [data["input"]]}, claims=claims)
    probe = Probe(plan, plan.args, plan.kwargs)
    pair = Pair(**data["pair"])
    return (
        claims[0] if claims else None,
        probe,
        pair,
        tuple(data["announced_fields"]),
        data["expected"],
    )


def _check(path):
    claim, probe, pair, fields, expected = _read(path)
    normalized = normalize(pair, claim, announced_fields=fields)
    assert normalized is None or isinstance(normalized, Pair)
    finding = None if normalized is None else compare(claim, probe, normalized)
    if not expected["card"]:
        assert finding is None
        return
    assert normalized is not None, "A positive example was filtered out"
    assert isinstance(finding, Finding)
    assert finding.kind == expected["kind"]
    assert finding.probe == probe
    assert finding.claim == claim
    assert finding.evidence == normalized


waiting = _placeholder(normalize) or _placeholder(compare)


@pytest.mark.parametrize(
    "path", [None] if waiting else CASES, ids=lambda p: p.stem if p else "pending"
)
def test_compare_contract(path, capsys):
    if path is None:
        with capsys.disabled():
            print("\n等待实现")
        pytest.skip("等待实现")
    _check(path)
