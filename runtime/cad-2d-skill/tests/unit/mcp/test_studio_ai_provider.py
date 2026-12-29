"""No real credentials, DNS, provider traffic, or desktop services are used."""
import io
import json
import socket
from unittest.mock import MagicMock

import pytest

from cad_skill_core.mcp import studio_ai as ai


CONTEXT = {"handles": ["AB", "CC"], "baseline_sha256": "a" * 64, "unit": "mm"}
REQUEST = {"provider": "openai", "api_key": "mock-only-token", "model": "m",
           "instruction": "把 #AB 的孔径改成16", "context": CONTEXT}
STEP = {"op": "resize_hole", "new_diameter": 16, "handles": ["AB"]}
CONTENT = json.dumps({"operations": [STEP]})


@pytest.mark.parametrize("protocol,path,auth,reply", [
    ("openai", "/v1/chat/completions", "Authorization",
     {"choices": [{"message": {"content": CONTENT}}]}),
    ("responses", "/v1/responses", "Authorization",
     {"output": [{"type": "reasoning"}, {"type": "message",
                                          "content": [{"type": "output_text", "text": CONTENT}]}]}),
    ("anthropic", "/v1/messages", "x-api-key", {"content": [{"type": "text", "text": CONTENT}]}),
    ("gemini", "/v1beta/models/m:generateContent", "x-goog-api-key",
     {"candidates": [{"content": {"parts": [{"text": CONTENT}]}}]}),
    ("ollama", "/api/chat", "Authorization", {"message": {"content": CONTENT}}),
])
def test_protocols_and_data_minimization(monkeypatch, protocol, path, auth, reply):
    post = MagicMock(return_value=reply)
    monkeypatch.setattr(ai, "_post", post)
    result = ai.plan({**REQUEST, "provider": protocol})
    assert result["plan"]["baseline_sha256"] == CONTEXT["baseline_sha256"]
    assert result["plan"]["operations"] == [STEP]
    url, route, local, headers, payload = post.call_args.args
    assert route == path
    assert local == (protocol == "ollama")
    assert headers[auth].endswith(REQUEST["api_key"])
    assert "把 #AB" in json.dumps(payload, ensure_ascii=False)
    assert REQUEST["api_key"] not in str([result, url, route, payload])
    assert CONTEXT["baseline_sha256"] not in str(payload)


def test_custom_base_url_and_fenced_json(monkeypatch):
    post = MagicMock(return_value={"choices": [{"message": {"content": "\x60\x60\x60json\n" + CONTENT + "\n\x60\x60\x60"}}]})
    monkeypatch.setattr(ai, "_post", post)
    result = ai.plan({**REQUEST, "model": "custom/llama:7b", "api_key": "",
                      "base_url": "http://localhost:8080/compat/v1/chat/completions/"})
    assert result["plan"]["operations"] == [STEP]
    assert post.call_args.args[1:4] == ("/compat/v1/chat/completions", True, {})


@pytest.mark.parametrize("request_update", [
    {"context": {**CONTEXT, "drawing": "private"}}, {"context": {"handles": []}},
    {"context": {"handles": ["ZZ"]}}, {"context": {"handles": ["01", "01"]}},
    {"context": {"handles": ["AB"], "baseline_sha256": "broken"}},
    {"model": "../../file"}, {"model": ""}, {"api_key": "key\r\nHeader: value"},
    {"instruction": " "}, {"instruction": "x" * 4001}, {"provider": "unknown"},
    {"base_url": "https://name:pw@localhost"}, {"base_url": "http://example.com"},
    {"base_url": "https://example.org/../private"}, {"base_url": "https://example.org/api?key=abc"},
    {"base_url": "https://example.org:0"}, {"base_url": "file:///x"}, {"file_path": "private"},
])
def test_reject_before_transport(monkeypatch, request_update):
    post = MagicMock()
    monkeypatch.setattr(ai, "_post", post)
    with pytest.raises(ai.StudioAIError):
        ai.plan({**REQUEST, **request_update})
    post.assert_not_called()


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.0.25",
                                     "::1", "::ffff:127.0.0.1", "fd12::42", "224.0.0.1"])
def test_mixed_dns_blocked_before_connect(monkeypatch, address):
    sock = MagicMock()
    monkeypatch.setattr(socket, "socket", sock)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", (address, 443))])
    with pytest.raises(ai.StudioAIError):
        ai.plan(REQUEST)
    sock.assert_not_called()


def test_dns_pinned_and_redirects_not_followed(monkeypatch):
    dns = MagicMock(return_value=[(2, 1, 6, "", ("1.1.1.1", 443))])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    sock, tls, conn = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(socket, "socket", sock)
    monkeypatch.setattr(ai.ssl, "create_default_context", tls)
    monkeypatch.setattr(ai.http.client, "HTTPSConnection", conn)
    response = conn.return_value.getresponse.return_value.__enter__.return_value
    response.status = 302
    with pytest.raises(ai.StudioAIError, match="302"):
        ai.plan(REQUEST)
    dns.assert_called_once()
    sock.return_value.connect.assert_called_once_with(("1.1.1.1", 443))
    tls.return_value.wrap_socket.assert_called_once_with(sock.return_value, server_hostname="api.openai.com")
    conn.return_value.request.assert_called_once()
    response.read.assert_not_called()
    conn.return_value.close.assert_called_once()


@pytest.mark.parametrize("step", [
    {"op": "delete_entities", "handles": ["AB"]}, {"op": "modify_where", "where": {}},
    {**STEP, "handles": ["FF"]}, {**STEP, "handles": []}, {**STEP, "new_diameter": False},
    {**STEP, "new_diameter": 0}, {**STEP, "new_diameter": float("nan")},
    {**STEP, "new_diameter": float("inf")}, {**STEP, "new_diameter": "15"},
    {**STEP, "sync_dimensions": False}, {**STEP, "code": "something"},
    {"op": "move_entities", "handles": ["AB"], "dx": 0, "dy": 0},
    {"op": "update_text", "handles": ["AB"], "new_text": "%<field>%"},
    {"op": "fillet_corner", "handles": ["AB"], "radius": 1},
])
def test_model_cannot_expand_scope_or_bypass_checks(step):
    with pytest.raises(ai.StudioAIError):
        ai.validate_plan({"operations": [step]}, CONTEXT)


def test_valid_scope_and_operations():
    operations = [STEP, {"op": "resize_linear", "new_length": 10, "axis": "auto"},
                  {"op": "move_entities", "dx": -5, "dy": 0},
                  {"op": "update_text", "new_text": "改版"},
                  {"op": "fillet_corner", "radius": 2},
                  {"op": "chamfer_corner", "distance1": 4, "distance2": 2}]
    accepted = ai.validate_plan({"operations": [{**s, "handles": ["ab", "cc"]} for s in operations]}, CONTEXT)
    assert accepted["schema_version"] == "cad-revision-ir/v2"
    assert accepted["operations"][0]["handles"] == CONTEXT["handles"]
    for bad in ({"baseline_sha256": "b" * 64}, {"replay_context": {}}, {"operations": [STEP] * 17}):
        with pytest.raises(ai.StudioAIError):
            ai.validate_plan({**accepted, **bad}, CONTEXT)


@pytest.mark.parametrize("raw", ["broken mock-only-token", '{"operations":[],"operations":' + CONTENT[14:],
                                 json.dumps({"operations": [STEP], "rationale_zh": REQUEST["api_key"]})])
def test_malformed_or_reflected_response_is_not_echoed(monkeypatch, raw):
    monkeypatch.setattr(ai, "_post", lambda *a: {"choices": [{"message": {"content": raw}}]})
    with pytest.raises(ai.StudioAIError) as error:
        ai.plan(REQUEST)
    assert REQUEST["api_key"] not in str(error.value)


@pytest.mark.parametrize("data", [
    {"error": "private", "choices": [{"message": {"content": CONTENT}}]},
    {"choices": [{"message": {"content": CONTENT}, "finish_reason": "length"}]},
    {"choices": [{"message": {"content": CONTENT}, "finish_reason": "tool_calls"}]},
])
def test_provider_did_not_finish(monkeypatch, data):
    monkeypatch.setattr(ai, "_post", lambda *a: data)
    with pytest.raises(ai.StudioAIError):
        ai.plan(REQUEST)


@pytest.mark.parametrize("oversize", [False, True])
def test_loopback_http_wire_and_size_limit(monkeypatch, oversize):
    data = json.dumps({"message": {"content": CONTENT}}).encode()
    if oversize:
        data += b" " * ai._MAX_RESPONSE
    packet = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(data) + data
    sock = MagicMock()
    sock.makefile.return_value = io.BytesIO(packet)
    connect = MagicMock(return_value=sock)
    monkeypatch.setattr(ai, "_connect", connect)
    request = {**REQUEST, "provider": "ollama", "api_key": ""}
    if oversize:
        with pytest.raises(ai.StudioAIError, match="过长"):
            ai.plan(request)
    else:
        assert ai.plan(request)["plan"]["operations"] == [STEP]
    connect.assert_called_once_with("127.0.0.1", 11434, True)
    wire = b"".join(call.args[0] for call in sock.sendall.call_args_list)
    assert wire.startswith(b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1:11434")
    assert b"Authorization" not in wire
    assert json.loads(wire.split(b"\r\n\r\n")[1])["stream"] is False
    sock.close.assert_called()
