"""Match selected cards to independent reference executions, only after the review."""

import ast
import re
from difflib import SequenceMatcher

from .compare import lost_text
from .normalize import value
from .schema import Card, Label, Pair, Plan, Probe, Score


def _literal(node, env):
    """Read literal arguments, without importing or running a reference script."""
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        return [_literal(item, env) for item in node.elts]
    if isinstance(node, ast.Dict):
        return {
            _literal(k, env): _literal(v, env) for k, v in zip(node.keys, node.values, strict=True)
        }
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        text, n = _literal(node.left, env), _literal(node.right, env)
        if isinstance(text, str) and type(n) is int and 0 <= n <= 65536 and len(text) * n <= 65536:
            return text * n
    return ast.literal_eval(node)


def _receiver_matches(func, owner, bindings, receiver):
    """Use a known constructor when two objects expose identically named methods."""
    if not owner:
        return True
    if not isinstance(func, ast.Attribute):
        return False
    instance = func.value
    if isinstance(instance, ast.Name):
        instance = bindings.get(instance.id, instance)
    if not isinstance(instance, ast.Call):
        return ast.unparse(instance).split(".")[-1] == owner
    constructor = ast.unparse(instance.func).split(".")
    if constructor[-1] == "__new__":
        return constructor[-2:] == [owner, "__new__"] and (receiver is None or "attrs" in receiver)
    receiver = receiver or {}
    if constructor[-1] != owner or "attrs" in receiver:
        return False
    if any(isinstance(a, ast.Starred) for a in instance.args):
        return False
    return (
        len(instance.args) == len(receiver.get("args", []))
        and {kw.arg for kw in instance.keywords} == receiver.get("kwargs", {}).keys()
    )


class _ReferenceCalls(ast.NodeVisitor):
    """Trace literal arguments in source order. Never import or invoke the reference."""

    def __init__(self, target, receiver):
        self.owner, _, self.method = target.rpartition(".")
        self.receiver = receiver
        self.env, self.bindings, self.helpers = {}, {}, {}
        self.calls = []
        self.budget = 64

    def _bind(self, name, expr, scope):
        self.bindings[name] = expr
        try:
            self.env[name] = _literal(expr, scope)
        except (KeyError, ValueError, TypeError):
            self.env.pop(name, None)

    def visit_Assign(self, node):
        self.visit(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._bind(target.id, node.value, self.env)

    def visit_FunctionDef(self, node):
        self.helpers[node.name] = node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        pass

    def visit_Lambda(self, node):
        pass

    def visit_For(self, node):
        it = node.iter
        if not (isinstance(it, ast.Call) and ast.unparse(it.func) == "range" and len(it.args) == 1):
            return
        try:
            n = _literal(it.args[0], self.env)
        except (KeyError, ValueError, TypeError):
            return
        if type(n) is not int or not 1 <= n <= 32:
            return
        first = len(self.calls)
        for stmt in node.body:
            self.visit(stmt)
        body = self.calls[first:]
        if len(body) == 1:
            args, kwargs, count = body[0]
            self.calls[first] = (args, kwargs, count * n)
        elif len(body) * n <= 32:
            self.calls[first:] = body * n

    def _helper(self, fn, call):
        if self.budget <= 0:
            return
        self.budget -= 1
        outer, bindings, helpers = self.env, self.bindings, self.helpers
        self.env, self.bindings, self.helpers = outer.copy(), bindings.copy(), helpers.copy()
        # Exclude the current definition from recursive expansion.
        self.helpers.pop(fn.name)
        params = [*fn.args.posonlyargs, *fn.args.args]
        for arg in [*params, *fn.args.kwonlyargs]:
            self.env.pop(arg.arg, None)
            self.bindings.pop(arg.arg, None)
        for arg, expr in zip(reversed(params), reversed(fn.args.defaults), strict=False):
            self._bind(arg.arg, expr, outer)
        for arg, expr in zip(params, call.args, strict=False):
            self._bind(arg.arg, expr, outer)
        for keyword in call.keywords:
            if keyword.arg:
                self._bind(keyword.arg, keyword.value, outer)
        for stmt in fn.body:
            self.visit(stmt)
        self.env, self.bindings, self.helpers = outer, bindings, helpers

    def visit_Call(self, call):
        self.generic_visit(call)
        if isinstance(call.func, ast.Name) and call.func.id in self.helpers:
            self._helper(self.helpers[call.func.id], call)
            return
        if ast.unparse(call.func).split(".")[-1] != self.method:
            return
        if not _receiver_matches(call.func, self.owner, self.bindings, self.receiver):
            return
        try:
            args = [_literal(arg, self.env) for arg in call.args]
            kwargs = {k.arg: _literal(k.value, self.env) for k in call.keywords}
        except (KeyError, ValueError, TypeError):
            return
        self.calls.append((args, kwargs, 1))


def _shape(a, b):
    """Preserve structure, not incidental names or sample prose."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_shape(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_shape(x, y) for x, y in zip(a, b, strict=True))
    if not isinstance(a, str):
        return a == b
    if a == b:
        return True
    if not a or not b or len(a.splitlines()) != len(b.splitlines()):
        return False
    # Repeated input is often a length probe, including for small limits.
    if len(set(a)) == 1 and len(a) > 1 and len(a) != len(b):
        return False
    if a.startswith('"') and re.match(r'^"[^"]+\s[^"]+"', a):
        if not re.match(r'^"[^"]+\s[^"]+"', b):
            return False
    if a.count("\\") or b.count("\\"):

        def width(s):
            return max((len(x) for x in re.findall(r"\\+", s)), default=0)

        if width(a) != width(b) and not (a.startswith('"') and b.startswith('"')):
            return False
    flags = r"(?<!\S)--?[\w-]+"
    if re.findall(flags, a) != re.findall(flags, b):
        return False
    if a.startswith(("[", "{")):
        x, y = value(a), value(b)
        if isinstance(x, (dict, list)):
            return _shape(x, y)
    if re.fullmatch(r"[\w./-]+\.\w+", a):
        return a.rpartition(".")[2] == b.rpartition(".")[2]
    return True


def _anchor(a, b):
    """Require positive evidence beyond the type of an argument."""
    if a == b:
        return True
    if isinstance(a, dict):
        return any(_anchor(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return any(_anchor(v, w) for v, w in zip(a, b, strict=True))
    if not isinstance(a, str):
        return False
    if len(a) > 1 and len(set(a)) == 1 and len(b) == len(a):
        return True
    if isinstance(value(a), (list, dict)) and value(a) == value(b):
        return True
    # Escaping depth, punctuation runs and option names can survive different sample text.
    tokens = re.compile(r"[^\w\s]{2,}|(?<!\S)--?[\w-]+")
    return bool(set(tokens.findall(a)) & set(tokens.findall(b)))


def _similar(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, str):
        return a == b or SequenceMatcher(None, a[:4096], b[:4096]).ratio() >= 0.68
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_similar(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _same_effect(label, finding, args):
    old, new = label.old, label.new
    pair = finding.evidence
    left, right = pair.old[0], pair.new[0]
    for a, b in ((old, left), (new, right)):
        if a["exception"] != b["exception"] or a["exit_code"] != b["exit_code"]:
            return False
    if old["exception"] or new["exception"]:
        return all(
            not a["exception"] or _similar(a["message"] or "", b["message"] or "")
            for a, b in ((old, left), (new, right))
        )
    before, after, x, y = [
        value(r["stdout"].replace("\r\n", "\n")) for r in (old, new, left, right)
    ]
    if (before == after) != (x == y):
        return False
    if args and finding.probe.args and before == after == args[0]:
        return x == y == finding.probe.args[0]
    if finding.probe.plan.observe == "stdout":
        reference = Pair(label.probe, [old], [new], True, "", False, "", "")
        probe = Probe(Plan(observe="stdout"), args, {})
        missing = lost_text(probe, reference)
        if missing:
            return missing == lost_text(finding.probe, pair)
    return _similar(before, x) and _similar(after, y)


def _matches(card: Card, label: Label) -> bool:
    """Sequentially assigned filenames are not evidence of equivalent generated probes."""
    f = card.finding
    if f.kind != label.kind:
        return False
    if not label.source and not label.old and not label.new:
        return f.evidence.name.removesuffix(".py") == label.probe.removesuffix(".py")
    if not label.source or not label.old or not label.new:
        return False
    q = f.probe
    name = (card.function or q.plan.target or "").split(":")[-1]
    reader = _ReferenceCalls(name, q.plan.receiver)
    reader.visit(ast.parse(label.source))
    calls = reader.calls
    if q.plan.adapter == "sequence":
        steps = [(a.get("args", []), a.get("kwargs", {}), a.get("repeat", 1)) for a in q.args]
    else:
        steps = [(q.args, q.kwargs, 1)]
    if not calls or len(calls) != len(steps):
        return False
    for (args, kwargs, count), (a, k, n) in zip(calls, steps, strict=True):
        if count != n or not _shape(args, a) or not _shape(kwargs, k):
            return False
        if not (
            args == a and kwargs == k or args and _anchor(args, a) or kwargs and _anchor(kwargs, k)
        ):
            return False
        if (
            len(args) > 1
            and isinstance(args[0], str)
            and args[0].isidentifier()
            and args[0] != a[0]
        ):
            return False
    return _same_effect(label, f, calls[-1][0])


def score(cards: list[Card], gold: list[Label]) -> Score:
    """Maximize one-to-one strong matches first. Weak matches are reported separately."""
    ordered = sorted(gold, key=lambda g: g.strength == "weak")
    edges = [[i for i, g in enumerate(ordered) if _matches(card, g)] for card in cards]

    def assign(index, used):
        if index == len(cards):
            return []
        choices = [assign(index + 1, used)]
        for i in edges[index]:
            if i not in used:
                choices.append([(index, i), *assign(index + 1, used | {i})])
        return max(
            choices,
            key=lambda pairs: (sum(ordered[i].strength == "strong" for _, i in pairs), len(pairs)),
        )

    matches = assign(0, set())
    hit, weak = [], []
    for ci, gi in matches:
        ref = ordered[gi]
        row = {"probe": ref.probe, "card": cards[ci].finding.evidence.name}
        (hit if ref.strength == "strong" else weak).append(row)
    misses = tuple(
        g.probe
        for i, g in enumerate(ordered)
        if g.strength == "strong" and i not in {idx for _, idx in matches}
    )
    extra = tuple(
        c.finding.evidence.name for i, c in enumerate(cards) if i not in {idx for idx, _ in matches}
    )
    return Score(len(hit), len(misses), len(extra), tuple(hit), misses, extra, tuple(weak))
