"""In-process public entry clients for a single probe."""

import asyncio
import importlib.util
import inspect
import json
import os
import runpy
import sys
import traceback
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlencode, urlsplit


@contextmanager
def _capture(redirect):
    with TemporaryFile(mode="w+", encoding="utf-8") as stream, redirect(stream):
        yield stream


def _text(stream):
    stream.flush()
    stream.seek(0)
    return stream.read()


def _command(command, argv):
    root = Path(os.environ["PYTHONPATH"]).resolve()
    path = (root / command["file"]).resolve()
    name = command["modules"].get(os.environ["AFTERMESS_REVISION"])
    if not path.is_relative_to(root) or path.suffix != ".py":
        raise ImportError("Invalid command script")
    original, paths = sys.argv, sys.path[:]
    code = 0
    failure = {}
    with _capture(redirect_stdout) as out, _capture(redirect_stderr) as err:
        sys.argv = [str(path), *argv]
        try:
            if name:
                spec = importlib.util.find_spec(name)
                if not spec or not spec.origin or Path(spec.origin).resolve() != path:
                    raise ImportError(f"Expected {name} in the selected revision")
                runpy.run_module(name, run_name="__main__", alter_sys=True)
            else:
                sys.path.insert(0, str(path.parent))
                runpy.run_path(str(path), run_name="__main__")
        except SystemExit as exc:
            if exc.code is not None and not isinstance(exc.code, int):
                print(exc.code, file=sys.stderr)
                code = 1
            else:
                code = exc.code or 0
        except Exception as exc:
            code = 1
            failure = {"exception": type(exc).__name__, "message": str(exc)}
            sys.stderr.writelines(traceback.format_exception_only(type(exc), exc))
        finally:
            sys.argv, sys.path[:] = original, paths
        return {"exit_code": code, "stdout": _text(out), "stderr": _text(err), **failure}


def _reply(status, headers, body, request, failure=None):
    result = {"status": status}
    text = body.decode("utf-8", "replace")
    try:
        result["body"] = json.loads(text)
    except ValueError:
        result["body"] = text
    if request.get("select"):
        result["headers"] = {k.lower(): v for k, v in headers}
        result = {key: _pick(result, key) for key in request["select"]}
    if failure is not None:
        # A server may send a generic error page and then re-raise the original failure.
        # A narrow response projection must not turn a failed setup into a passing check.
        result.update(status=status, exception=type(failure).__name__, message=str(failure))
    return result


def _pick(obj, selector):
    for name in selector.split("."):
        if isinstance(obj, dict) and name in obj:
            obj = obj[name]
        elif isinstance(obj, list) and name.isdecimal() and int(name) < len(obj):
            obj = obj[int(name)]
        else:
            return {"missing": True}
    return obj


def _header_bytes(value):
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode()


class _Client:
    """Send complete requests to the app, including middleware and streamed frames."""

    def __init__(self, app, loop, stack):
        self.app = app
        self.loop = loop
        self.client = None
        self.state = {}
        if callable(getattr(app, "test_client", None)):
            self.client = app.test_client()
            if hasattr(self.client, "__enter__"):
                stack.enter_context(self.client)
        else:
            lifespan = getattr(getattr(app, "router", None), "lifespan_context", None)
            if lifespan:
                cm = lifespan(app)
                self.state = loop.run(cm.__aenter__()) or {}
                stack.callback(lambda: loop.run(cm.__aexit__(None, None, None)))

    def send(self, req):
        if self.client is not None:
            params = {
                "method": req["method"],
                "headers": req.get("headers", {}),
                "query_string": req.get("query", {}),
            }
            if "json" in req:
                params["json"] = req["json"]
            if "body" in req:
                params["data"] = req["body"]
            res = self.client.open(req["path"], **params)
            return _reply(res.status_code, res.headers.items(), res.get_data(), req)
        return self.loop.run(self._asgi(req))

    async def _asgi(self, req):
        raw = (
            json.dumps(req["json"], ensure_ascii=False) if "json" in req else req.get("body", "")
        ).encode()
        headers = {"host": "offline.invalid", "content-length": str(len(raw))}
        if "json" in req:
            headers["content-type"] = "application/json"
        headers.update({k.lower(): v for k, v in req.get("headers", {}).items()})
        path = urlsplit(req["path"])
        query = urlencode(req.get("query", {}), doseq=True)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": req["method"],
            "scheme": "http",
            "path": path.path,
            "raw_path": path.path.encode(),
            "root_path": "",
            "state": dict(self.state),
            "query_string": "&".join(s for s in (path.query, query) if s).encode(),
            "client": ("127.0.0.1", 8000),
            "server": ("offline.invalid", 80),
            "headers": [(k.encode("ascii"), _header_bytes(v)) for k, v in headers.items()],
        }
        started = False
        done = asyncio.Event()
        status = None
        response_headers = []
        chunks = []

        async def receive():
            nonlocal started
            if not started:
                started = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(event):
            nonlocal status
            if event["type"] == "http.response.start":
                status = event["status"]
                response_headers.extend(
                    (k.decode("latin-1"), v.decode("latin-1")) for k, v in event.get("headers", [])
                )
            elif event["type"] == "http.response.body":
                chunks.append(event.get("body", b""))
                if not event.get("more_body", False):
                    done.set()

        failure = None
        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            if status is None:
                raise
            failure = exc
        if status is None:
            raise RuntimeError("No HTTP response")
        return _reply(status, response_headers, b"".join(chunks), req, failure)


def _public(config, binding, loop, stack, load):
    if config["adapter"] == "cli":
        return _command(config["command"], config["calls"][0]["args"])
    app = load(binding, {})()
    if inspect.isawaitable(app):
        app = loop.run(app)
    client = _Client(app, loop, stack)
    replies = [client.send(req) for req in config["calls"][0]["args"]]
    return replies[0] if len(replies) == 1 else replies
