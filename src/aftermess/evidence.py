"""Choose supported findings without consulting labels or the reference probes."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from difflib import SequenceMatcher

from .compare import check_available, failed_entry, lost_text, passes
from .normalize import environment_error, error_details, value
from .quality import (
    channel,
    comparable,
    independent,
    presentation_only,
    supplied_types,
    type_compatible,
    weak_input,
)
from .quality import invalid_call as _invalid_call
from .runner import outcome
from .schema import Claim, Finding, Pair, Probe


@dataclass(frozen=True)
class Review:
    probe: Probe
    claim: Claim | None
    pair: Pair
    finding: Finding | None


MIN_PRIORITY = 3


def argument_mismatch(probe, pair):
    """Only a failure on the same supplied type in both revisions invalidates the call."""
    old, new = (error_details(r)[1] for r in (pair.old[0], pair.new[0]))
    return old == new and old not in (None, "NoneType") and old in supplied_types(probe)


def _null_failure(probe, pair):
    return all(
        error_details(r)[1] == "NoneType" for r in pair.old + pair.new
    ) and "NoneType" in supplied_types(probe)


def type_controls(probes: list[Probe], pairs: list[Pair]) -> dict[str, str]:
    """Before discarding a type failure, find another input accepted via the same channel."""
    errors = defaultdict(list)
    for q, p in zip(probes, pairs, strict=True):
        if p.old and p.new and _null_failure(q, p):
            errors[channel(q)].append((q, p.name))
    controls = {}
    if not errors:
        return controls
    for q, p in zip(probes, pairs, strict=True):
        matches = errors.get(channel(q))
        if not matches or p.observed == "timeout" or len(p.new) != 2 or p.new[0] != p.new[1]:
            continue
        # A mechanical variation can take a no-op path on both revisions.
        # It needs to show a repair of its own to establish an independent call.
        if q.mutation and not (
            len(p.old) == 2 and p.old[0] == p.old[1] and outcome(p.old[0])[0] == "error"
        ):
            continue
        run = p.new[0]
        if (
            outcome(run)[0] != "stdout"
            or environment_error(run)
            or failed_entry(value(run["stdout"]), q.plan.adapter)
        ):
            continue
        if "Blocked by local offline run:" in run["stdout"]:
            continue
        for other, name in matches:
            if name not in controls and independent(q, other) and type_compatible(other, q):
                controls[name] = p.name
    return controls


def _control(item):
    """A check can be calibrated with an independently successful fix in the same batch."""
    check = item.probe.plan.check
    if not item.claim or item.claim.kind != "fix" or not check or item.pair.observed == "timeout":
        return False
    old, new = item.pair.old[0], item.pair.new[0]
    adapter = item.probe.plan.adapter
    return (
        not item.finding
        and check_available(item.probe, item.pair)
        and not _invalid_call(old)
        and not _invalid_call(new)
        and not failed_entry(value(new["stdout"]), adapter)
        and not passes(check, old, old, adapter)
        and passes(check, new, old, adapter)
    )


def _document_changed(probe):
    """Bulk edits to all records can change the document being tested."""
    if not probe.mutation:
        return False
    field = {"args": probe.plan.args, "kwargs": probe.plan.kwargs}
    for part in probe.mutation.parts():
        field = field[part]
    return isinstance(field, str) and len(field.splitlines()) > 1


def _grounded(item):
    """Look for an input mentioned in the promise, independently of its expected answer."""
    words = re.compile(r"[\w-]{3,}")
    mentioned = set(words.findall(item.claim.quote.casefold()))
    supplied = str([item.probe.args, item.probe.kwargs]).casefold()
    return bool(mentioned.intersection(words.findall(supplied)))


def _fix(item, examples):
    q, pair = item.probe, item.pair
    old, new = pair.old[0], pair.new[0]
    check = q.plan.check
    adapter = q.plan.adapter
    if check and passes(check, new, old, adapter):
        return 0, "原本就满足检查，无法确认存在待修复的问题"
    if check and (control := getattr(pair, "type_control", "")):
        if check.op == "no_error" or _grounded(item):
            return 5, "同一调用方式下，另一输入在新版正常返回 · " + control
        return 2, "类型错误与承诺原文或检查缺少对应关系 · " + control
    if item.finding.needs_control and not examples:
        return 0, "结果相同，缺少同一承诺下的独立成功对照"
    if q.mutation and _document_changed(q):
        return 0, "变体改写了多行内容，原检查未必适用"
    if old["timeout"]:
        if check and check.op != "unchanged" and (not q.mutation or examples):
            return 3, "新版两次均未通过独立检查，旧版超时，对照缺失"
        return 0, "旧版超时，缺少可用于变体的成功对照"
    if (
        q.mutation
        and not item.finding.needs_control
        and not any(other.probe.mutation for other in examples)
    ):
        return 0, "同一检查没有通过的相邻变体"
    if q.plan.origin.startswith("forward:"):
        if not examples or old["exception"] or new["exception"]:
            return 0, "转发检查缺少同一入口和外部回复下的成功对照"
        if not value(new["stdout"]) or not value(old["stdout"]):
            return 0, "未在两个版本中都观察到下游方法调用"
    if (
        examples
        and check
        and (not old["exception"] and not new["exception"] or check.op == "no_error")
    ):
        return 5, "同一承诺和检查在另一输入上已修复 · " + examples[0].pair.name
    if q.plan.watch and not value(new["stdout"]) and not value(old["stdout"]):
        return 0, "未观察到指定方法被调用"
    if check and passes(check, old, old, adapter) and not q.mutation:
        if check.op in ("contains", "not_contains") and not _grounded(item):
            return 0, "检查文本缺少与承诺输入对应的证据"
        return 4, "旧版通过检查，新版未通过"
    if q.plan.watch and check and not q.mutation and not new["exception"] and value(new["stdout"]):
        return 4, "实际调用所传的参数不符合承诺检查"
    if adapter in {"http", "cli", "scenario"} and failed_entry(value(new["stdout"]), adapter):
        return 4, "公共入口返回失败状态且未通过检查"
    if adapter not in {"direct", "public", "scenario", "sequence"} or q.plan.observe in {
        "calls",
        "exception",
    }:
        return 0, "依赖模拟状态，缺少能验证该检查的对照"
    if old["exception"] or new["exception"]:
        if adapter not in {"direct", "public"}:
            return 0, "多步调用中断，无法确认检查描述的内容"
        return 0, "调用异常，无法确认检查描述的内容"
    if (
        check
        and isinstance(check.value, str)
        and check.value
        and check.value in item.claim.quote
        and _grounded(item)
    ):
        return 3, "说明直接写明了检查的内容"
    return 0, "未证实检查与说明中的行为对应"


def _returned(data):
    if isinstance(data, list):
        for v in data:
            yield from _returned(v)
    elif isinstance(data, dict):
        if "$return" in data:
            yield data["$return"]
        for v in data.values():
            yield from _returned(v)


def _vanished(probe, old, new):
    """Check whether supplied dependency results used to reach the user."""
    for result in _returned(probe.plan.receiver):
        parts = result if isinstance(result, list) else [result]
        if any(isinstance(v, str) and v and v in old and v not in new for v in parts):
            return True
    return False


def _selector(probe):
    if len(probe.args) > 1 and isinstance(probe.args[0], str):
        return probe.plan.target, probe.args[0]
    return None


def _scope(item):
    """Recognize the same call or the same edit, not just the same function name."""
    q, pair = item.probe, item.pair
    target = q.plan.target, q.plan.observe
    yield (*target, "call", json.dumps([q.args, q.kwargs, q.plan.receiver], sort_keys=True))
    a, b = pair.old[0], pair.new[0]
    if a["exception"] or b["exception"] or a["stdout"] == b["stdout"]:
        return
    left, right = a["stdout"], b["stdout"]
    if max(len(left), len(right)) <= 4096:
        edits = tuple(
            (left[i:j], right[k:m])
            for op, i, j, k, m in SequenceMatcher(None, left, right).get_opcodes()
            if op != "equal"
        )
        yield (*target, "edit", edits)


def _accepted(item):
    """Group newly accepted input by the actual entry point and the kind of error resolved."""
    plan = item.probe.plan
    old, new = item.pair.old[0], item.pair.new[0]
    if not old["exception"] or outcome(new)[0] != "stdout" or plan.observe != "return":
        return None
    if plan.adapter not in {"direct", "public"} or plan.watch:
        return None
    entry = (
        (plan.entry or "").removeprefix("public:")
        or getattr(item.pair, "function", "")
        or plan.target
    )
    # Do not equate one service, mode or state setup with another.
    setup = json.dumps([plan.env, plan.stubs, plan.receiver], sort_keys=True)
    return entry, setup, old["exception"], new["stdout"]


def _state_difference(q, before, after):
    """Separate different follow-up state from a change in the return value alone."""
    if not isinstance(before, list) or not isinstance(after, list):
        return
    actions = []
    for s in q.args:
        if s["op"] == "upgrade":
            actions.clear()
        elif s["op"] in ("call", "method") and s.get("record", True):
            actions.extend([s["op"]] * s.get("repeat", 1))
    if len(actions) != len(before) or len(before) != len(after) or "call" not in actions:
        return
    final = actions.index("call")
    changed = {
        i
        for i, (a, b) in enumerate(zip(before, after, strict=True))
        if type(a) is not type(b) or a != b
    }
    if any(i > final and actions[i] == "method" for i in changed):
        return 4, "相同操作后，后续方法读到的状态不同", q.plan.origin
    if changed and all(actions[i] == "call" for i in changed):
        return 3, "同一操作序列中的返回值变化", "state:response"


def _side(item, examined, losses, accepted):
    q, pair = item.probe, item.pair
    plan = q.plan
    old, new = pair.old[0], pair.new[0]
    source = plan.origin.split(":")[0]
    if item.claim and item.claim.kind == "unchanged":
        if plan.check and not lost_text(q, pair) and passes(plan.check, new, old, plan.adapter):
            return 0, "输出有变化，但承诺要求保持的属性仍满足检查", ""
        return 5, "违反明确的不变承诺", "unchanged"
    if loss := lost_text(q, pair):
        if len(losses.get(_selector(q), ())) > 1:
            return 6, "同一调用方式在多种输入下丢失了原先可见的内容", loss
        return 5, "原输出包含输入文本，新输出丢失内容", loss
    if (
        not item.claim
        and not plan.origin
        and plan.check
        and (
            not passes(plan.check, old, old, plan.adapter)
            and passes(plan.check, new, old, plan.adapter)
        )
    ):
        return 0, "题目自带检查且新版通过，缺少独立的日常用法证据", ""
    if not item.claim and not plan.origin.startswith("replay:") and _accepted(item) in accepted:
        return 0, "同一入口已证实修复同类异常且返回完全相同的内容", ""
    if new["exception"] or old["exception"] or new["exit_code"] or old["exit_code"]:
        if source == "boundary" and not old["exception"]:
            return 5, "旧版接受同一参数，新版拒绝", plan.origin
        if plan.origin.startswith("replay:unchanged:"):
            return 5, "未改动的调用点产生新的异常行为", str(new["exception"])
        if plan.observe == "exception" and not plan.origin:
            return 0, "只有异常标记，没有既有调用点或输出佐证", ""
        if old["exception"] and new["exception"] and not plan.origin:
            return 0, "两版均抛出异常，缺少既有调用点佐证", ""
        if plan.adapter == "mock" and old["exception"]:
            return 0, "旧版模拟依赖调用失败", ""
        return 3, "异常行为发生变化", str(new["exception"])
    if source in {"adapted", "replay", "legacy"} and _vanished(q, old["stdout"], new["stdout"]):
        return 4, "原本能看到的依赖返回数据消失", "missing data"
    if plan.adapter == "mock":
        return 0, "只有模拟对象的输出变化，缺少实际调用的佐证", ""
    before, after = (value(r["stdout"]) for r in (old, new))
    if source == "state" and plan.adapter == "scenario":
        if effect := _state_difference(q, before, after):
            return effect
    if failed_entry(after, plan.adapter) and not failed_entry(before, plan.adapter):
        return 5, "公共入口在相同输入下返回新的失败状态", "entry failure"
    shape = f"{type(before).__name__} → {type(after).__name__}"
    if before and not after and type(before) is not type(after):
        return 4, "返回数据丢失且类型改变", shape
    if source == "container" and bool(before) != bool(after):
        return 4, "增减一层容器后，返回值在空与非空之间变化", shape
    if any(key in examined for key in _scope(item)):
        return 0, "同一调用或输出改动已在承诺题中检查", ""
    if plan.origin.startswith("replay:new:"):
        return 0, "仅在本次新增或修改的用法中出现", ""
    return 2, "未声明的日常用法输出变化", shape


def assess(reviews: list[Review], *, include_side_effects: bool = False):
    """Return every candidate with its evidence or a reason to retain it only in the report."""
    controls = defaultdict(list)
    examined = set()
    accepted = set()
    losses = defaultdict(set)
    for item in reviews:
        if item.claim:
            examined.update(_scope(item))
        if _control(item):
            controls[channel(item.probe)].append(item)
            if (key := _accepted(item)) is not None and item.finding is None:
                accepted.add(key)
        if include_side_effects and item.finding and item.finding.kind == "side_effect":
            if (key := _selector(item.probe)) and (loss := lost_text(item.probe, item.pair)):
                losses[key].add(loss)
    for item in reviews:
        f = item.finding
        if f is None or (not include_side_effects and f.kind != "not_fixed"):
            continue
        probe, pair = item.probe, item.pair
        if not check_available(probe, pair):
            yield replace(f, priority=0, support="承诺检查依赖已屏蔽的不稳定字段")
            continue
        if not getattr(pair, "type_control", "") and (
            reason := weak_input(probe, pair.old[0], pair.new[0])
        ):
            yield replace(f, priority=0, support=reason)
            continue
        if f.kind == "not_fixed":
            examples = [
                other
                for other in controls[channel(probe)]
                if independent(probe, other.probe) and comparable(probe, other.probe)
            ]
            rank, reason = _fix(item, examples)
            group = (f.claim.id,)
        else:
            rank, reason, effect = _side(item, examined, losses, accepted)
            group = (effect,)
        presentation = bool(rank and not lost_text(probe, pair) and presentation_only(probe, pair))
        yield replace(f, priority=rank, support=reason, group=group, presentation=presentation)
