import hashlib
import json
from unittest.mock import Mock

import pytest

from aftermess import model


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("AFTERMESS_BASE_URL", "https://example.invalid/proxy/v1/")
    monkeypatch.setenv("AFTERMESS_API_KEY", "sample-credential")
    monkeypatch.setenv("AFTERMESS_MODEL", "test-v1")
    # Any unmocked default transport is a test failure, even on a development machine.
    for name in ("HTTPConnection", "HTTPSConnection"):
        monkeypatch.setattr(model.http.client, name, Mock(side_effect=AssertionError("network")))


def response(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


def test_cache_reuses_equivalent_input_and_excludes_credentials(tmp_path, monkeypatch):
    fake = Mock(return_value=response('{"claims":["原文"]}'))
    payload = {"b": [{"y": 1, "x": 2}], "a": "private input"}
    answer = model.request_json("task", payload, cache_dir=tmp_path, provider=fake)
    answer["claims"].append("edited")
    url, key, body = fake.call_args.args
    assert url == "https://example.invalid/proxy/v1/chat/completions"
    assert key == "sample-credential"
    assert body["model"] == "test-v1" and body["response_format"] == {"type": "json_object"}
    system, user = body["messages"]
    assert system == {"role": "system", "content": "task"}
    assert user["role"] == "user" and json.loads(user["content"]) == payload

    monkeypatch.delenv("AFTERMESS_API_KEY")
    result = model.request_json(
        "task", {"a": "private input", "b": [{"x": 2, "y": 1}]}, cache_dir=tmp_path
    )
    assert result == {"claims": ["原文"]}
    fake.assert_called_once()
    (file,) = tmp_path.iterdir()
    assert file.suffix == ".json" and len(bytes.fromhex(file.stem)) == hashlib.sha256().digest_size
    assert json.loads(file.read_bytes()) == result


def test_cache_is_scoped_to_task_payload_model_and_endpoint(tmp_path, monkeypatch):
    fake = Mock(side_effect=[response(json.dumps({"i": i})) for i in range(5)])

    def get(task="a", n=1):
        return model.request_json(task, {"n": n}, cache_dir=tmp_path, provider=fake)["i"]

    assert [get(), get(), get("b"), get(n=2)] == [0, 0, 1, 2]
    monkeypatch.setenv("AFTERMESS_MODEL", "test-v2")
    assert get() == 3
    monkeypatch.setenv("AFTERMESS_BASE_URL", "https://other.invalid/v1")
    assert get() == 4
    assert len(list(tmp_path.iterdir())) == 5


@pytest.mark.parametrize("name", ["AFTERMESS_API_KEY", "AFTERMESS_MODEL", "AFTERMESS_BASE_URL"])
def test_missing_configuration(name, tmp_path, monkeypatch):
    monkeypatch.delenv(name)
    fake = Mock()
    with pytest.raises(ValueError, match=name):
        model.request_json("task", {}, provider=fake, cache_dir=tmp_path)
    fake.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "raw",
    [
        {"choices": []},
        response("[]"),
        response("not json"),
        response(None),
        response('{"k":NaN}'),
        {"choices": [{"message": {"content": "{}"}, "finish_reason": "length"}]},
    ],
)
def test_invalid_response_is_never_cached(raw, tmp_path):
    fake = Mock(side_effect=[raw, response('{"ok":true}')])
    with pytest.raises(ValueError):
        model.request_json("a", {}, provider=fake, cache_dir=tmp_path)
    assert not list(tmp_path.iterdir())
    assert model.request_json("a", {}, provider=fake, cache_dir=tmp_path) == {"ok": True}


def test_failed_provider_and_corrupt_cache(tmp_path):
    fake = Mock(side_effect=[TimeoutError, response("{}"), response('{"n": 2}')])
    with pytest.raises(TimeoutError):
        model.request_json("a", {}, provider=fake, cache_dir=tmp_path)
    assert not list(tmp_path.iterdir())
    model.request_json("a", {}, provider=fake, cache_dir=tmp_path)
    (entry,) = tmp_path.iterdir()
    entry.write_bytes(b"{")
    assert model.request_json("a", {}, provider=fake, cache_dir=tmp_path) == {"n": 2}
    assert json.loads(entry.read_bytes()) == {"n": 2}


def test_request_shape_and_http_error_redaction(tmp_path, monkeypatch):
    transport = Mock()
    monkeypatch.setattr(model.http.client, "HTTPSConnection", transport)
    conn = transport.return_value
    reply = conn.getresponse.return_value
    reply.status = 401
    reply.read.return_value = b"sample-credential"
    with pytest.raises(RuntimeError, match="401") as err:
        model.request_json("task", {}, cache_dir=tmp_path)
    assert "sample-credential" not in str(err.value)
    assert not list(tmp_path.iterdir())
    conn.close.assert_called_once()
    reply.status = 200
    reply.read.return_value = json.dumps(response('{"result":"ok"}')).encode()
    assert model.request_json("task", {}, cache_dir=tmp_path) == {"result": "ok"}
    transport.assert_called_with("example.invalid", None, timeout=60)
    assert conn.request.call_args.args == ("POST", "/proxy/v1/chat/completions")
    conn.sock.settimeout.assert_called_with(600)
    assert conn.request.call_args.kwargs["headers"]["Authorization"] == "Bearer sample-credential"
    assert json.loads(conn.request.call_args.kwargs["body"])["model"] == "test-v1"


def test_disconnection_retries_use_bounded_backoff_and_cache_only_success(tmp_path, monkeypatch):
    send = Mock(
        side_effect=[
            model.http.client.RemoteDisconnected(),
            model.http.client.IncompleteRead(b"{}"),
            TimeoutError(),
            response('{"items":[]}'),
        ]
    )
    pauses = []
    monkeypatch.setattr(model, "_post", send)
    monkeypatch.setattr(model.time, "sleep", pauses.append)
    for _ in range(2):
        assert model.request_json("task", {}, cache_dir=tmp_path) == {"items": []}
    assert pauses == [4, 8, 16]
    assert send.call_count == 4
    assert len(list(tmp_path.iterdir())) == 1


def test_disconnection_exhaustion_never_retries_a_custom_sender(tmp_path, monkeypatch):
    send = Mock(side_effect=ConnectionResetError())
    pauses = []
    monkeypatch.setattr(model, "_post", send)
    monkeypatch.setattr(model.time, "sleep", pauses.append)
    with pytest.raises(ConnectionResetError):
        model.request_json("task", {}, cache_dir=tmp_path)
    assert send.call_count == 4 and pauses == [4, 8, 16]
    send.reset_mock()
    with pytest.raises(ConnectionResetError):
        model.request_json("task", {}, provider=send, cache_dir=tmp_path)
    assert send.call_count == 1 and pauses == [4, 8, 16]
    assert not list(tmp_path.iterdir())
