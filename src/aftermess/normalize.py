"""Separate unavailable observations from differences in output content."""

import ast
import json
import re
from dataclasses import dataclass, replace

from .console import printed_exception
from .runner import outcome, summarize
from .schema import Claim, Observation, Pair
from .stability import location, shared_mask


@dataclass(frozen=True)
class NormalizedPair(Pair):
    reasons: tuple[str, ...]
    original: Pair
    function: str = ""
    removed_fields: tuple[str, ...] = ()
    masked_paths: tuple[tuple, ...] = ()
    type_control: str = ""


def value(text: str):
    """Read the harness JSON or a literal printed by an older probe. Never execute it."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        pass
    try:
        node = ast.parse(text.strip(), mode="eval")
        # Python repr uses a bare nan for missing numeric measurements.
        for part in ast.walk(node):
            if isinstance(part, ast.Name) and part.id == "nan":
                return ast.literal_eval(_Numbers().visit(node))
        return ast.literal_eval(node)
    except (ValueError, SyntaxError, RecursionError, TypeError, OverflowError):
        return text


class _Numbers(ast.NodeTransformer):
    def visit_Name(self, node):
        return ast.Constant(float("nan")) if node.id == "nan" else node


# Restrict substitutions to generated path components and object representations.
_VOLATILE = re.compile(
    r"(?P<address>(?<= at )0x[0-9a-f]+(?=>))"
    r"|(?P<tree>(?<=[\\/])(?:old|new)-[a-z0-9_]{8}(?=[\\/]))"
    r"|(?P<temp>(?<=[\\/])(?:tmp|temp|probes-)[a-z0-9_-]{6,}(?=[\\/]|$|[\s'\"\\)]))",
    re.I,
)


def _clean_text(text, notes):
    def mask(match):
        name = match.lastgroup
        if name == "address":
            notes.append("内存地址")
            return "<address>"
        if name == "temp" and not re.search(
            r"(?:^|[\\/])(?:tmp|temp|T|tmp-tests|(?:old|new)-[a-z0-9_]{8})[\\/]$",
            text[: match.start()],
            re.I,
        ):
            return match[0]
        notes.append("临时路径")
        return "<worktree>" if name == "tree" else "<tmp>"

    if "\r\n" in text:
        notes.append("CRLF 换行")
        text = text.replace("\r\n", "\n")
    return _VOLATILE.sub(mask, text)


def failure_signature(run: Observation, adapter: str) -> tuple[str, str] | None:
    """Identify a single typed failure in the observation or its public entry results."""
    if run["timeout"]:
        return None
    rows = [run]
    if adapter in {"cli", "scenario", "http"}:
        data = value(run["stdout"])
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            command = adapter != "http" and type(item.get("exit_code")) is int
            server_error = type(item.get("status")) is int and item["status"] >= 500
            if command or server_error:
                rows.append(item)
    failures = set()
    for row in rows:
        kind, message = row.get("exception"), row.get("message")
        if isinstance(kind, str) and kind:
            if not isinstance(message, str):
                return None
            failures.add((kind, _clean_text(message, []).strip()))
        else:
            for key in ("stdout", "stderr", "captured_stdout"):
                if error := printed_exception(row.get(key)):
                    failures.add((error[0], _clean_text(error[1], []).strip()))
    return failures.pop() if len(failures) == 1 else None


def _lines(data, notes):
    if isinstance(data, str):
        return _clean_text(data, notes)
    if isinstance(data, dict):
        return {k: _lines(v, notes) for k, v in data.items()}
    if isinstance(data, (tuple, list)):
        return type(data)(_lines(v, notes) for v in data)
    return data


def _clean(run, notes):
    text = run["stdout"]
    msg = _clean_text(run["message"], notes) if run["message"] else run["message"]
    if "\\r\\n" in text or _VOLATILE.search(text):
        raw = value(text)
        fixed = _lines(raw, notes)
        if repr(fixed) != repr(raw):
            text = _render(fixed, text) if not isinstance(raw, str) or raw != text else fixed
    cleaned = {**run, "stdout": _clean_text(text, notes), "message": msg}
    for key in ("stderr", "captured_stdout"):
        if key in run:
            cleaned[key] = _clean_text(run[key], notes)
    # The audit trail stays on the raw observations, outside behavior comparisons.
    cleaned.pop("version_queries", None)
    return cleaned


def _remove_added(old, new, fields, removed, path=()):
    """Prune additions only at corresponding nodes. Preserve edits to existing fields."""
    if isinstance(old, dict) and isinstance(new, dict):
        kept = {}
        for k, v in new.items():
            key = (*path, str(k))
            if k not in old and (k in fields or ".".join(key) in fields):
                removed.add(".".join(key))
            elif k in old:
                kept[k] = _remove_added(old[k], v, fields, removed, key)
            else:
                kept[k] = v
        return kept
    if isinstance(old, (list, tuple)) and type(old) is type(new):
        return type(new)(
            _remove_added(old[i], v, fields, removed, path) if i < len(old) else v
            for i, v in enumerate(new)
        )
    return new


def _chunks(a, b):
    return (
        isinstance(a, (tuple, list))
        and type(a) is type(b)
        and a
        and b
        and a != b
        and all(isinstance(x, str) for x in (*a, *b))
        and "".join(a) == "".join(b)
    )


def _missing(run: Observation, function: str) -> bool:
    msg = run["message"] or ""
    error = run["exception"]
    if error == "ImportError" and msg == "Target unavailable in this revision":
        return True
    source, _, name = function.rpartition(":")
    if error == "ImportError":
        attr = re.search(r"cannot import name ['\"]([^'\"]+)['\"]", msg)
        return bool(attr and attr[1] == name.split(".")[-1])
    if error == "AttributeError":
        attr = re.search(r"has no attribute ['\"]([^'\"]+)['\"]", msg)
        owner = re.search(r"'([^']+)' (?:object )?has no attribute", msg)
        if "." in name and owner and owner[1].split(".")[-1] != name.split(".")[-2]:
            return False
        return bool(attr and attr[1] == name.split(".")[-1])
    if error == "ModuleNotFoundError":
        module = re.fullmatch(r"No module named '([^']+)'", msg)
        path = source.removeprefix("src/").removesuffix(".py").replace("/", ".")
        return bool(module and (not path or (path + ".").startswith(module[1] + ".")))
    return False


def environment_error(run: Observation) -> str:
    """Group setup failures without suppressing arbitrary value or type errors."""
    return error_details(run)[0]


def _owner(kind, message):
    if kind in {"AttributeError", "TypeError"}:
        match = re.search(
            r"'(?:types\.)?(SimpleNamespace|str|int|dict|list|NoneType|float|bool|tuple|bytes|set)' object (?:has no attribute|is not)\b",
            message,
        )
        if match:
            return match[1]
    return None


def error_details(run: Observation) -> tuple[str, str | None]:
    """Identify both the failure category and the type named by an operation error."""
    kind = run["exception"] or ""
    message = run["message"] or ""
    if kind:
        return _failure_reason(kind, message), _owner(kind, message)
    # Public clients keep unhandled failures alongside the response or command output.
    if '"stderr"' in run["stdout"] or '"exception"' in run["stdout"]:
        data = value(run["stdout"])
        for reply in data if isinstance(data, list) else (data,):
            if not isinstance(reply, dict):
                continue
            # Argument parsers exit before application code receives any input.
            if (
                reply.get("exit_code") == 2
                and "stdout" in reply
                and isinstance(reply.get("stderr"), str)
                and re.search(r"(?im)^usage:\s", reply["stderr"])
                and re.search(
                    r"(?im)\berror:\s+(?:argument\b|the following arguments|unrecognized arguments|ambiguous option|one of the arguments)",
                    reply["stderr"],
                )
            ):
                return "调用签名不匹配", None
            if not (
                isinstance(reply.get("exception"), str) and isinstance(reply.get("message"), str)
            ):
                continue
            command = reply.get("exit_code") and {"stderr", "stdout"} <= reply.keys()
            http = type(reply.get("status")) is int and reply["status"] >= 500
            if command or http:
                if reason := _failure_reason(reply["exception"], reply["message"]):
                    return reason, _owner(reply["exception"], reply["message"])
    return "", None


def _failure_reason(kind: str, message: str) -> str:
    if kind == "RuntimeError" and message == "Offline response queue exhausted":
        return "外部响应配置不足"
    if kind == "StateSetupError":
        return "升级初始状态创建失败"
    if kind == "ImportError" and message == "Nested local functions cannot be imported directly":
        return "调用入口不可用"
    if kind in {"OSError", "FileNotFoundError", "ImportError"} and re.search(
        r"cannot open shared object file|dll load failed|library not loaded:|\[winerror 126\]"
        r"|could not find module .*\.dll|(?:cannot load|failed to load) (?:shared )?library",
        message,
        re.I,
    ):
        return "缺少系统库"
    if kind in {"FileNotFoundError", "NotADirectoryError", "IsADirectoryError"}:
        return "文件不可用"
    if kind in {"ModuleNotFoundError", "ImportError"}:
        return "导入失败"
    if kind == "TypeError" and re.search(
        r"unexpected keyword argument|missing .*required (?:positional|keyword-only) argument"
        r"|takes .* (?:positional )?arguments? but .* (?:was|were) given"
        r"|got multiple values for argument|positional-only arguments? passed as keyword"
        r"|takes no (?:keyword )?arguments|too many positional arguments",
        message,
    ):
        return "调用签名不匹配"
    if _owner(kind, message):
        return "调用类型不匹配"
    if kind == "TypeError" and re.search(
        r"unsupported operand type|indices must be integers|is not (?:subscriptable|iterable|callable)"
        r"|expected (?:str|bytes|int|float|list|dict|a path|a string)\b.*\b(?:got|not)\b"
        r"|must be (?:str|bytes|int|float|list|dict|a string)\b.*\bnot\b",
        message,
    ):
        return "调用类型不匹配"
    if (
        re.search(r"Missing(?:APIKey|Credential|Config|Setting|Environment|Token)", kind, re.I)
        or kind == "KeyError"
        and re.fullmatch(
            r"[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|CONFIG|PASSWORD|CREDENTIALS)", message.strip("'\"")
        )
        or kind
        and re.search(
            r"(?:missing|required|must (?:supply|set)|not configured).{0,35}(?:api[_ -]?key|credentials?|environment variable|config(?:uration)? file)"
            r"|(?:api[_ -]?key|credentials?|environment variable|config(?:uration)? file).{0,55}(?:missing|not (?:set|found|configured|provided)|required|must be set)",
            message,
            re.I,
        )
    ):
        return "缺少配置"
    return ""


def _shared_failure(runs, type_control):
    details = {error_details(r) for r in runs}
    categories = {reason for reason, _ in details}
    if len(categories) != 1:
        return ""
    reason = categories.pop()
    if reason == "调用类型不匹配":
        owners = {owner for _, owner in details}
        if owners == {"NoneType"}:
            return "" if type_control else reason
        # Defer named built-in failures until the caller can check the supplied arguments.
        if owners.isdisjoint({None, "SimpleNamespace"}):
            return ""
    return reason


def timeout_side(pair: Pair) -> str:
    """Return the missing side only when both trials timed out on exactly one revision."""
    if len(pair.old) != 2 or len(pair.new) != 2 or not pair.stable:
        return ""
    if all(r["timeout"] for r in pair.old) and not any(r["timeout"] for r in pair.new):
        return "old"
    if all(r["timeout"] for r in pair.new) and not any(r["timeout"] for r in pair.old):
        return "new"
    return ""


def unavailable(
    pair: Pair, function: str = "", *, type_control: str = "", allow_partial: bool = False
) -> str:
    """A failed observation cannot establish an old or new behavior."""
    if not pair.stable or pair.observed == "unstable":
        return "不稳定"
    missing = timeout_side(pair) if allow_partial else ""
    if pair.old and pair.new and pair.observed != "timeout":
        runs = pair.old + pair.new
        reason = _shared_failure(runs, type_control or getattr(pair, "type_control", ""))
        if reason and not any(r["timeout"] for r in runs):
            if reason == "导入失败" and function and _missing(pair.old[0], function):
                return "旧版没有该函数"
            return "无法评估：" + reason
    for key, side, runs in (("old", "旧版", pair.old), ("new", "新版", pair.new)):
        if key == missing:
            continue
        if not runs:
            return side + "无结果"
        if any(run["timeout"] for run in runs):
            return "超时"
        if any(r != runs[0] for r in runs[1:]):
            return "不稳定"
        if any(
            "Blocked by local offline run:" in (run[key] or "")
            for run in runs
            for key in ("stdout", "message")
        ):
            return side + "无结果（离线保护）"
        if missing and (problem := environment_error(runs[0])):
            return "无法评估：" + problem
    if pair.observed == "timeout" and not missing:
        return "超时"
    if missing != "old" and _missing(pair.old[0], function):
        return "旧版没有该函数"
    return ""


def _render(data, original):
    if original == data and isinstance(data, str):
        return original
    end = "\n" if original.endswith("\n") else ""
    try:
        json.loads(original)
    except (ValueError, RecursionError):
        return repr(data) + end
    return json.dumps(data, ensure_ascii=False) + end


def _recover(pair, cleaned, notes):
    """Preserve the raw pair. Only use a field mask for successful repeat runs."""
    if (
        len(pair.old) != 2
        or len(pair.new) != 2
        or pair.observed == "timeout"
        or all(side[0] == side[1] for side in (pair.old, pair.new))
        or any(run["timeout"] for run in pair.old + pair.new)
        or any(
            side[0] != side[1] and any(outcome(run)[0] != "stdout" for run in side)
            for side in (cleaned.old, cleaned.new)
        )
        or any("Blocked by local offline run:" in run["stdout"] for run in pair.old + pair.new)
    ):
        return cleaned, ()
    paths = ()
    if any(s[0] != s[1] for s in (cleaned.old, cleaned.new)):
        recovered = shared_mask(
            *([value(r["stdout"]) for r in side] for side in (cleaned.old, cleaned.new))
        )
        if not recovered:
            return cleaned, ()
        a, b, paths = recovered
        for side, data in ((cleaned.old, a), (cleaned.new, b)):
            if side[0]["exception"] or side[0]["exit_code"]:
                continue
            text = _render(data, side[0]["stdout"])
            for run in side:
                run["stdout"] = text
        notes.extend("屏蔽不稳定字段 " + location(path) for path in paths)
    return replace(cleaned, **summarize(cleaned.old, cleaned.new)), paths


def normalize(
    pair: Pair,
    claim: Claim | None,
    *,
    announced_fields: tuple[str, ...] = (),
    function: str = "",
    stream: bool | None = None,
    reasons: list[str] | None = None,
    type_control: str = "",
) -> NormalizedPair | None:
    """Keep raw observations intact and expose reasons even for discarded pairs."""
    notes = []
    old, new = [_clean(r, notes) for r in pair.old], [_clean(r, notes) for r in pair.new]
    cleaned = replace(pair, old=old, new=new)
    cleaned, masked = _recover(pair, cleaned, notes)
    skip = unavailable(
        cleaned,
        function or (claim.target if claim else ""),
        type_control=type_control,
        allow_partial=bool(claim and claim.kind == "fix"),
    )
    if skip:
        if reasons is not None:
            reasons.append(skip)
        return None

    if side := timeout_side(cleaned):
        notes.append("旧版超时，对照缺失" if side == "old" else "新版超时，仅检查旧版")

    removed_fields = set()
    if outcome(old[0])[0] == outcome(new[0])[0] == "stdout":
        for a, b in zip(old, new, strict=True):
            if a["stdout"] == b["stdout"]:
                continue
            left, right = value(a["stdout"]), value(b["stdout"])
            if announced_fields:
                removed = set()
                right = _remove_added(left, right, set(announced_fields), removed)
                if removed:
                    removed_fields.update(removed)
                    notes.extend("已声明的新字段 " + k for k in sorted(removed))
                    b["stdout"] = (
                        a["stdout"] if repr(left) == repr(right) else _render(right, b["stdout"])
                    )
            if stream is not False and _chunks(left, right):
                notes.append("流式分块边界")
                b["stdout"] = a["stdout"]
    unique = tuple(dict.fromkeys(notes))
    if reasons is not None:
        reasons.extend(unique)
    return NormalizedPair(
        **{
            **vars(cleaned),
            "masked_paths": masked,
            "type_control": type_control,
            "old": old,
            "new": new,
            "reasons": unique,
            "original": pair,
            "function": function,
            "removed_fields": tuple(sorted(removed_fields)),
        }
    )
