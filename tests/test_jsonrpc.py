# -*- coding: utf-8 -*-
"""Ядро JSON-RPC: коды ошибок, пакеты, ping, проверка аргументов инструментов."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import onec_debug
import onec_debug.mcp_server as server

REPO_ROOT = Path(__file__).resolve().parents[1]


def call(req):
    return server.process_jsonrpc_request(req)


def test_invalid_json_returns_parse_error():
    resp = server.handle_raw_message("{не json")

    assert resp["error"]["code"] == -32700
    assert resp["id"] is None


@pytest.mark.parametrize("value", [1, "text", None, True])
def test_non_object_message_is_invalid_request(value):
    assert call(value)["error"]["code"] == -32600


def test_empty_batch_is_invalid_request():
    resp = call([])

    assert resp["error"]["code"] == -32600
    assert resp["id"] is None


def test_batch_returns_only_real_responses():
    resp = call(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]
    )

    assert isinstance(resp, list)
    assert len(resp) == 1
    assert resp[0]["id"] == 1


def test_batch_of_notifications_has_no_response():
    assert call([{"jsonrpc": "2.0", "method": "notifications/initialized"}]) is None


def test_batch_reports_invalid_item_and_keeps_order():
    resp = call([1, {"jsonrpc": "2.0", "id": 2, "method": "ping"}])

    assert isinstance(resp, list)
    assert len(resp) == 2
    assert resp[0]["error"]["code"] == -32600
    assert resp[1]["result"] == {}


def test_ping_returns_empty_result():
    assert call({"jsonrpc": "2.0", "id": 5, "method": "ping"})["result"] == {}


def test_unknown_method_with_id_returns_method_not_found():
    assert call({"jsonrpc": "2.0", "id": 6, "method": "unknown"})["error"]["code"] == -32601


def test_unknown_method_without_id_has_no_response():
    assert call({"jsonrpc": "2.0", "method": "unknown"}) is None


@pytest.mark.parametrize("version", server.SUPPORTED_PROTOCOL_VERSIONS)
def test_initialize_negotiates_supported_version(version):
    resp = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}})

    assert resp["result"]["protocolVersion"] == version


def test_initialize_falls_back_to_newest_version():
    resp = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})

    assert resp["result"]["protocolVersion"] == server.SUPPORTED_PROTOCOL_VERSIONS[0]


def test_initialize_reports_package_version():
    resp = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})

    assert resp["result"]["serverInfo"]["version"] == onec_debug.__version__


def test_unknown_tool_is_invalid_params():
    resp = call({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope", "arguments": {}}})

    assert resp["error"]["code"] == -32602


def test_missing_required_argument_is_invalid_params():
    resp = call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "onec_start_debugging", "arguments": {}},
        }
    )

    assert resp["error"]["code"] == -32602
    assert "base" in resp["error"]["message"]


def test_wrong_argument_type_is_invalid_params():
    resp = call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "onec_set_breakpoints", "arguments": {"breakpoints": "oops"}},
        }
    )

    assert resp["error"]["code"] == -32602


def test_unknown_argument_is_invalid_params():
    resp = call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "onec_list_bases", "arguments": {"extra": 1}},
        }
    )

    assert resp["error"]["code"] == -32602


SESSION_CALLS = {
    "onec_set_breakpoints": {"breakpoints": []},
    "onec_get_targets": {},
    "onec_get_call_stack": {},
    "onec_continue": {},
    "onec_step_over": {},
    "onec_step_into": {},
    "onec_step_out": {},
}


@pytest.mark.parametrize("tool,args", SESSION_CALLS.items())
def test_tools_without_session_report_error(tool, args, monkeypatch):
    monkeypatch.setattr(server, "ACTIVE_SESSION", None)

    resp = call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
    )

    assert resp["result"]["isError"] is True


def test_tool_exception_is_reported_as_is_error(monkeypatch):
    def boom():
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(server, "list_known_bases", boom)

    resp = call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "onec_list_bases", "arguments": {}},
        }
    )

    assert resp["result"]["isError"] is True
    assert "база недоступна" in resp["result"]["content"][0]["text"]


def test_stdio_survives_garbage_batch_and_ping():
    payload = "\n".join(
        [
            "мусор",
            '[{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]',
            '{"jsonrpc": "2.0", "id": 2, "method": "ping"}',
            '{"jsonrpc": "2.0", "id": 3, "method": "tools/list"}',
        ]
    ) + "\n"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(REPO_ROOT)

    result = subprocess.run(
        [sys.executable, "-m", "onec_debug", "mcp"],
        input=payload,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 4, result.stdout
    parsed = [json.loads(line) for line in lines]
    assert parsed[0]["error"]["code"] == -32700
    assert isinstance(parsed[1], list) and len(parsed[1]) == 1
    assert parsed[2]["result"] == {}
    assert parsed[3]["result"]["tools"]
