# -*- coding: utf-8 -*-
"""Определения инструментов MCP и разбор базовых сообщений JSON-RPC."""

from onec_debug.mcp_server import get_tool_definitions, process_jsonrpc_request

EXPECTED_TOOLS = [
    "onec_list_bases",
    "onec_start_debugging",
    "onec_set_breakpoints",
    "onec_get_targets",
    "onec_get_call_stack",
    "onec_wait_for_stop",
    "onec_continue",
    "onec_step_over",
    "onec_step_into",
    "onec_step_out",
    "onec_stop_debugging",
]


def test_tool_definitions_are_complete():
    tools = get_tool_definitions()

    assert [tool["name"] for tool in tools] == EXPECTED_TOOLS
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"


def test_initialize_reports_server_name():
    response = process_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})

    assert response["result"]["serverInfo"]["name"] == "1c-debug"


def test_tools_list_returns_definitions():
    response = process_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert response["result"]["tools"] == get_tool_definitions()


def test_notification_initialized_has_no_response():
    assert process_jsonrpc_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_stop_without_session_reports_idle():
    response = process_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "onec_stop_debugging", "arguments": {}},
        }
    )

    text = response["result"]["content"][0]["text"]
    assert '"idle"' in text
