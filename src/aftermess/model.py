"""JSON chat requests configured by the caller's environment.

AFTERMESS_BASE_URL is the API root including any version prefix, e.g.
https://example.invalid/v1. AFTERMESS_MODEL selects the deployment.
AFTERMESS_API_KEY is required only on cache misses.
"""

import hashlib
import http.client
import json
import os
import ssl
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from . import budget

Provider = Callable[[str, str, dict], dict]
DEFAULT_CACHE_DIR = Path(".local/model-cache")


_NAMES = {"AFTERMESS_BASE_URL", "AFTERMESS_MODEL", "AFTERMESS_API_KEY"}
_defaults: ContextVar[dict[str, str] | None] = ContextVar("defaults", default=None)


class TruncatedResponse(ValueError):
    """The service ended a reply at its output limit."""


class CacheMiss(LookupError):
    """An offline provider has no recorded response for this exact input."""


@contextmanager
def local_settings(path: Path):
    """Use only the three CLI settings for this invocation, without exporting secrets."""
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            name = name.strip()
            if not sep or name not in _NAMES:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] in ("'", '"') and value.endswith(value[0]):
                value = value[1:-1]
            values[name] = value
    token = _defaults.set(values)
    try:
        yield
    finally:
        _defaults.reset(token)


def prompt(name: str) -> str:
    folder = files("aftermess").joinpath("prompts")
    text = folder.joinpath(name + ".txt").read_text(encoding="utf-8")
    if name in {"generate", "generate_fixes"}:
        text += folder.joinpath("inputs.txt").read_text(encoding="utf-8")
    if name in {"generate", "generate_fixes", "generate_branches"}:
        text += "\n" + folder.joinpath("scenarios.txt").read_text(encoding="utf-8")
    return text


def _setting(name: str) -> str:
    defaults = _defaults.get() or {}
    value = os.environ.get(name, defaults.get(name, "")).strip()
    if not value:
        raise ValueError(f"Missing {name}")
    return value


def _encode(data: dict) -> str:
    return json.dumps(
        data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _decode(text: str) -> dict:
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            _encode(value)  # Reject non-finite numbers, including overflow on input.
            return value
    except (ValueError, TypeError):
        pass
    raise ValueError("Expected a JSON object")


def _timeout(maximum: float, deadline: float | None) -> float:
    if deadline is None:
        return maximum
    left = budget.remaining(deadline)
    if not left:
        raise budget.Exhausted
    return min(maximum, left)


def until(provider: Provider | None, deadline: float) -> Provider:
    """Charge planning to the same clock as preflight and the two checkouts."""

    def send(endpoint, key, body):
        _timeout(60, deadline)
        if provider is not None:
            return provider(endpoint, key, body)
        return _send(endpoint, key, body, deadline=deadline)

    return send


def _post(endpoint: str, key: str, body: dict, *, deadline: float | None = None) -> dict:
    """Perform a single request, without forwarding credentials to redirects."""
    url = urlsplit(endpoint)
    transport = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = transport(url.hostname, url.port, timeout=_timeout(60, deadline))
    try:
        connection.request(
            "POST",
            url.path,
            body=_encode(body).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        # Non-streaming responses may take minutes to produce a full batch of inputs.
        if connection.sock is not None:
            connection.sock.settimeout(_timeout(600, deadline))
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Provider returned HTTP {response.status}")
        return _decode(response.read().decode("utf-8"))
    finally:
        connection.close()


def _send(
    endpoint: str, key: str, body: dict, *, deadline: float | None = None, transport=None
) -> dict:
    """Retry only a broken connection, up to three times. Custom providers handle their own budget."""
    post = transport or _post
    for delay in (4, 8, 16):
        try:
            return post(endpoint, key, body, deadline=deadline)
        except (ConnectionError, TimeoutError, http.client.IncompleteRead, ssl.SSLEOFError):
            if deadline is not None and budget.remaining(deadline) <= delay:
                raise budget.Exhausted from None
            time.sleep(delay)
    return post(endpoint, key, body, deadline=deadline)


def _store(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    pending = Path(tmp.name)
    try:
        with tmp:
            tmp.write(_encode(result).encode())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def request_json(
    task: str,
    payload: dict,
    *,
    provider: Provider | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    max_tokens: int | None = None,
    cache_only: bool = False,
) -> dict:
    """Return a JSON object. An injected provider accepts endpoint, key and request body.

    Cache only parsed answers. The digest covers the endpoint and canonical request
    including task, payload, model and response format, excluding credentials.
    """
    if not isinstance(task, str) or not task.strip() or not isinstance(payload, dict):
        raise ValueError("A non-empty task and a JSON object are required")
    base = _setting("AFTERMESS_BASE_URL").rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("Invalid AFTERMESS_BASE_URL")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    body = {
        "model": _setting("AFTERMESS_MODEL"),
        "messages": [
            {"role": "system", "content": task},
            {"role": "user", "content": _encode(payload)},
        ],
        "response_format": {"type": "json_object"},
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    digest = hashlib.sha256(_encode({"endpoint": endpoint, "body": body}).encode()).hexdigest()
    path = cache_dir / f"{digest}.json"
    try:
        return _decode(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        pass

    if cache_only:
        raise CacheMiss("No complete response for this request")
    send = _send if provider is None else provider
    raw = send(endpoint, _setting("AFTERMESS_API_KEY"), body)
    try:
        choice = raw["choices"][0]
        if isinstance(choice, dict) and choice.get("finish_reason") == "length":
            raise TruncatedResponse("Truncated provider response")
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ValueError("Missing provider response content") from None
    result = _decode(content)
    _store(path, result)
    return result
