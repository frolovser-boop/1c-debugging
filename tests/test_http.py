# -*- coding: utf-8 -*-
"""Транспорт Streamable HTTP: коды ответов, сеансы MCP, токен, поток SSE."""

import http.client
import json
import socket
import threading
import time

import pytest

from onec_debug.http_transport import MAX_BODY_BYTES, broadcast, create_http_server, run_http_mcp_server

INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
}


@pytest.fixture
def make_server():
    servers = []

    def factory(**kwargs):
        kwargs.setdefault("keepalive_seconds", 1)
        server = create_http_server("127.0.0.1", 0, **kwargs)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield factory

    for server in servers:
        server.shutdown()
        server.server_close()


def request(server, method, path="/mcp", body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    data = body
    if body is not None and not isinstance(body, bytes):
        data = json.dumps(body).encode("utf-8")
    all_headers = {"Content-Type": "application/json"}
    all_headers.update(headers or {})
    conn.request(method, path, data, all_headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response, payload


def request_without_content_length(server, method, path="/mcp", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.putrequest(method, path, skip_accept_encoding=True)
    for name, value in (headers or {}).items():
        conn.putheader(name, value)
    conn.endheaders()
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response, payload


def initialize(server, headers=None):
    response, payload = request(server, "POST", body=INIT_BODY, headers=headers)
    return response, json.loads(payload) if payload else None


def test_initialize_returns_session_id(make_server):
    server = make_server()

    response, payload = initialize(server)

    assert response.status == 200
    assert response.getheader("Mcp-Session-Id")
    assert payload["result"]["protocolVersion"] == "2025-06-18"


def test_tools_list_requires_known_session(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

    ok, payload = request(server, "POST", body=body, headers={"Mcp-Session-Id": session_id})
    assert ok.status == 200
    assert len(json.loads(payload)["result"]["tools"]) == 10

    missing, _ = request(server, "POST", body=body)
    assert missing.status == 400

    unknown, _ = request(server, "POST", body=body, headers={"Mcp-Session-Id": "bogus"})
    assert unknown.status == 404


def test_notification_returns_202_without_body(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")

    response, payload = request(
        server,
        "POST",
        body={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Mcp-Session-Id": session_id},
    )

    assert response.status == 202
    assert payload == b""


def test_bad_requests(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")

    invalid_json, payload = request(server, "POST", body=b"{oops", headers={"Mcp-Session-Id": session_id})
    assert invalid_json.status == 400
    assert json.loads(payload)["error"]["code"] == -32700

    wrong_type, _ = request(server, "POST", body=INIT_BODY, headers={"Content-Type": "text/plain"})
    assert wrong_type.status == 415

    too_big, _ = request(server, "POST", body=b"{" + b" " * MAX_BODY_BYTES, headers={"Mcp-Session-Id": session_id})
    assert too_big.status == 413

    no_length, _ = request_without_content_length(server, "POST", headers={"Content-Type": "application/json"})
    assert no_length.status == 411


def test_unknown_path_and_method(make_server):
    server = make_server()

    not_found, _ = request(server, "POST", path="/other", body=INIT_BODY)
    assert not_found.status == 404

    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")
    not_allowed, _ = request(server, "PUT", body=b"", headers={"Mcp-Session-Id": session_id})
    assert not_allowed.status == 405
    assert "POST" in (not_allowed.getheader("Allow") or "")


def test_delete_closes_session(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")
    body = {"jsonrpc": "2.0", "id": 3, "method": "ping"}

    deleted, _ = request(server, "DELETE", headers={"Mcp-Session-Id": session_id})
    assert deleted.status == 204

    after, _ = request(server, "POST", body=body, headers={"Mcp-Session-Id": session_id})
    assert after.status == 404


def test_token_required(make_server):
    server = make_server(token="s3cret")

    no_token, _ = request(server, "POST", body=INIT_BODY)
    assert no_token.status == 401
    assert "Bearer" in (no_token.getheader("WWW-Authenticate") or "")

    wrong, _ = request(server, "POST", body=INIT_BODY, headers={"Authorization": "Bearer nope"})
    assert wrong.status == 401

    good, _ = request(server, "POST", body=INIT_BODY, headers={"Authorization": "Bearer s3cret"})
    assert good.status == 200

    health, _ = request(server, "GET", path="/health")
    assert health.status == 200


def test_origin_is_checked(make_server):
    server = make_server(allowed_origins=["https://tools.example"])

    evil, _ = request(server, "POST", body=INIT_BODY, headers={"Origin": "http://evil.example"})
    assert evil.status == 403

    local, _ = request(server, "POST", body=INIT_BODY, headers={"Origin": "http://localhost:3000"})
    assert local.status == 200

    allowed, _ = request(server, "POST", body=INIT_BODY, headers={"Origin": "https://tools.example"})
    assert allowed.status == 200


def test_non_loopback_without_token_refused():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    assert run_http_mcp_server(host="0.0.0.0", port=port, token="") == 2


def test_stream_requires_accept_header(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")

    response, _ = request(server, "GET", headers={"Mcp-Session-Id": session_id})
    assert response.status == 406


def test_stream_broadcast_and_single_stream(make_server):
    server = make_server()
    init_response, _ = initialize(server)
    session_id = init_response.getheader("Mcp-Session-Id")

    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("GET", "/mcp", headers={"Accept": "text/event-stream", "Mcp-Session-Id": session_id})
    stream = conn.getresponse()
    assert stream.status == 200
    assert "text/event-stream" in (stream.getheader("Content-Type") or "")

    deadline = time.time() + 5
    while not server.sessions.is_streaming(session_id) and time.time() < deadline:
        time.sleep(0.02)
    assert server.sessions.is_streaming(session_id)

    second = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    second.request("GET", "/mcp", headers={"Accept": "text/event-stream", "Mcp-Session-Id": session_id})
    assert second.getresponse().status == 409

    broadcast(server, {"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "stop"}})
    line = stream.fp.readline().decode("utf-8")
    assert line.startswith("data:")
    message = json.loads(line[len("data:"):].strip())
    assert message["params"]["data"] == "stop"

    conn.close()
    second.close()


def test_unsupported_protocol_version_header(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")

    rejected, _ = request(
        server,
        "POST",
        body={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        headers={"Mcp-Session-Id": session_id, "MCP-Protocol-Version": "1999-01-01"},
    )

    assert rejected.status == 400


def test_parallel_requests(make_server):
    server = make_server()
    response, _ = initialize(server)
    session_id = response.getheader("Mcp-Session-Id")
    body = {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}
    statuses = []
    lock = threading.Lock()

    def worker():
        try:
            result, _ = request(server, "POST", body=body, headers={"Mcp-Session-Id": session_id})
            with lock:
                statuses.append(result.status)
        except Exception as exc:  # pragma: no cover - диагностика
            with lock:
                statuses.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert len(statuses) == 30
    assert all(status == 200 for status in statuses), statuses
