# -*- coding: utf-8 -*-
"""Ожидание останова: разбор событий, цикл событий сеанса, инструменты MCP, уведомления.

Образцы ping_stop_*.xml сняты с dbgs 8.3.27.2342 (имена базы и сеансов заменены).
Образцы ping_targets_started.xml и ping_target_quit.xml собраны из тех же данных.
"""

import http.client
import json
import threading
import time
from pathlib import Path

import pytest

import onec_debug.debug_session as debug_session
import onec_debug.mcp_server as server
from onec_debug.callstack import parse_call_stack, parse_debug_events
from onec_debug.debug_session import DebugSession
from onec_debug.detector import BaseInfo, PlatformInfo
from onec_debug.http_transport import create_http_server
from onec_debug.rdbg import RdbgUnavailableError

FIXTURES = Path(__file__).parent / "fixtures"
BASE = BaseInfo("demo", 'Srvr="srv";Ref="demo";', False, "demo", r'/S"srv:1541\demo"', server_host="srv:1541", server_ref="demo")
SERVER_TARGET = "0c036f3f-e5b5-4c8b-92d1-b71740d28d88"
CLIENT_TARGET = "11111111-2222-3333-4444-555555555555"
TOP_MODULE = "08dbba81-68fb-49ef-8aac-9631fcfa87c6"
COMMON_MODULE_PROPERTY = "d5963243-262e-4398-b4d7-fb16d06484f6"


def fixture_text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


STOP_BP = fixture_text("ping_stop_breakpoint.xml")
STOP_STEP = fixture_text("ping_stop_after_step.xml")


# --- Разбор ответов сервера отладки ---

def test_parse_call_stack_of_breakpoint_stop():
    frames = parse_call_stack(STOP_BP)

    assert frames == [
        {
            "object_id": TOP_MODULE,
            "property_id": COMMON_MODULE_PROPERTY,
            "line": 213,
            "presentation": (
                "ОбщийМодуль.СтандартныеПодсистемыВызовСервера.Модуль."
                "ПараметрыРаботыКлиента(СвойстваКлиента = Структура)"
            ),
        }
    ]


def test_frames_go_from_top_to_bottom():
    frames = parse_call_stack(fixture_text("ping_stop_five_frames.xml"))

    assert [frame["line"] for frame in frames] == [28, 999, 953, 2198, 213]
    assert frames[0]["object_id"] == "b3bbcd07-a593-4591-9d7e-9a990c0acb62"
    assert frames[-1]["object_id"] == TOP_MODULE
    assert all(frame["presentation"].startswith("ОбщийМодуль.") for frame in frames)


def test_stop_event_fields():
    by_breakpoint = parse_debug_events(STOP_BP)[0]
    by_request = parse_debug_events(fixture_text("ping_stop_five_frames.xml"))[0]

    assert by_breakpoint["cmd"] == "callStackFormed"
    assert by_breakpoint["stop_by_breakpoint"] is True
    assert by_breakpoint["target"]["id"] == SERVER_TARGET
    assert by_breakpoint["target"]["targetType"] == "Server"
    assert by_request["stop_by_breakpoint"] is False


def test_target_events_are_parsed():
    started = parse_debug_events(fixture_text("ping_targets_started.xml"))
    quit_events = parse_debug_events(fixture_text("ping_target_quit.xml"))

    assert [(event["cmd"], event["target"]["id"]) for event in started] == [
        ("targetStarted", SERVER_TARGET),
        ("targetStarted", CLIENT_TARGET),
    ]
    assert started[1]["target"]["targetType"] == "ManagedClient"
    assert [(event["cmd"], event["target"]["id"]) for event in quit_events] == [("targetQuit", SERVER_TARGET)]


@pytest.mark.parametrize("text", ["", "   ", "не xml", "<response><broken", None])
def test_garbage_gives_empty_result(text):
    assert parse_debug_events(text) == []
    assert parse_call_stack(text) == []


def test_bom_prefix_is_ignored():
    assert len(parse_call_stack("\ufeff" + STOP_BP)) == 1


# --- Цикл событий сеанса ---

class ScriptedClient:
    """Подменный клиент RDBG: ответы pingDebugUIParams отдаются из очереди."""

    def __init__(self, targets=()):
        self._lock = threading.Lock()
        self._pings = []
        self.targets = list(targets)
        self.fail_targets = 0
        self.attached = []
        self.steps = []
        self.calls = []

    def push(self, status, text):
        with self._lock:
            self._pings.append((status, text))

    def attach_debug_ui(self, alias, ui_id):
        self.calls.append("attach_ui")
        return 200, ""

    def detach_debug_ui(self, alias, ui_id):
        self.calls.append("detach_ui")
        return 200, ""

    def set_auto_attach_settings(self, alias, ui_id):
        return 200, ""

    def get_dbg_targets(self, alias, ui_id):
        if self.fail_targets > 0:
            self.fail_targets -= 1
            raise RdbgUnavailableError("Сервер отладки ответил кодом 400")
        return [dict(target) for target in self.targets]

    def attach_detach_targets(self, alias, ui_id, attach=None, detach=None):
        self.attached.extend(attach or [])
        return 200, ""

    def ping_ui(self, alias, ui_id):
        with self._lock:
            if self._pings:
                return self._pings.pop(0)
        time.sleep(0.02)
        return 204, ""

    def step(self, alias, ui_id, target_id, action="Continue"):
        self.steps.append((target_id, action))
        self.calls.append(f"step:{action}")
        return 200, ""


@pytest.fixture
def start_session(monkeypatch):
    sessions = []
    monkeypatch.setattr(debug_session, "is_port_open", lambda host, port, timeout=0.5: True)
    monkeypatch.setattr(debug_session, "TARGET_REFRESH_SECONDS", 0.05)

    def factory(client):
        platform = PlatformInfo("8.3.27.1", "bin", None, None, None)
        session = DebugSession(base=BASE, platform=platform, dbgs_port=1550)
        session.client = client
        session.start(launch_client=False)
        sessions.append(session)
        return session

    yield factory

    for session in sessions:
        session.stop()


def wait_until(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_stop_that_already_happened_is_returned_at_once(start_session):
    client = ScriptedClient()
    client.push(200, STOP_BP)
    session = start_session(client)
    assert wait_until(lambda: session.current_stop is not None)

    started = time.monotonic()
    reason, stop = session.wait_for_stop(5)

    assert time.monotonic() - started < 1
    assert reason == "stopped"
    assert stop["target_id"] == SERVER_TARGET
    assert stop["target_type"] == "Server"
    assert stop["stop_by_breakpoint"] is True
    assert stop["frames"][0]["line"] == 213
    assert stop["raw_stack"] == STOP_BP


def test_stop_arriving_later_wakes_the_waiter(start_session):
    client = ScriptedClient()
    session = start_session(client)
    threading.Timer(0.3, client.push, args=(200, STOP_BP)).start()

    started = time.monotonic()
    reason, stop = session.wait_for_stop(5)

    assert reason == "stopped"
    assert 0.25 <= time.monotonic() - started < 3
    assert len(stop["frames"]) == 1


def test_timeout_is_not_an_error(start_session):
    session = start_session(ScriptedClient())

    assert session.wait_for_stop(0.2) == ("timeout", None)
    assert session.wait_for_stop(0) == ("timeout", None)


def test_one_stop_is_delivered_once_but_stays_current(start_session):
    client = ScriptedClient()
    client.push(200, STOP_BP)
    session = start_session(client)

    assert session.wait_for_stop(3)[0] == "stopped"
    assert session.wait_for_stop(0.2) == ("timeout", None)
    assert session.current_stop["target_id"] == SERVER_TARGET


def test_continue_resumes_stopped_target_and_next_stop_is_delivered(start_session):
    client = ScriptedClient()
    client.push(200, STOP_BP)
    session = start_session(client)
    assert session.wait_for_stop(3)[0] == "stopped"

    status, _ = session.step_over()

    assert status == 200
    assert client.steps == [(SERVER_TARGET, "Step")]
    assert session.current_stop is None

    client.push(200, STOP_STEP)
    reason, stop = session.wait_for_stop(3)
    assert reason == "stopped"
    assert [frame["line"] for frame in stop["frames"]] == [2198, 213]


def test_session_stop_wakes_the_waiter_and_detaches(start_session):
    client = ScriptedClient()
    session = start_session(client)
    result = {}
    waiter = threading.Thread(target=lambda: result.update(value=session.wait_for_stop(10)))
    waiter.start()
    time.sleep(0.2)

    started = time.monotonic()
    session.stop()
    waiter.join(timeout=3)

    assert time.monotonic() - started < 2
    assert result["value"] == ("session_stopped", None)
    assert client.calls.count("detach_ui") == 1


def test_session_stop_releases_stopped_target_before_detach(start_session):
    client = ScriptedClient()
    client.push(200, STOP_BP)
    session = start_session(client)
    assert wait_until(lambda: session.current_stop is not None)

    session.stop()

    assert client.steps == [(SERVER_TARGET, "Continue")]
    assert client.calls.index("step:Continue") < client.calls.index("detach_ui")


def test_targets_are_attached_from_list_and_events(start_session):
    client = ScriptedClient(targets=[{"id": "old-target", "targetType": "Server"}])
    session = start_session(client)

    assert session.wait_for_target(3) == "old-target"
    assert client.attached == ["old-target"]

    client.targets += [{"id": SERVER_TARGET}, {"id": CLIENT_TARGET}]
    client.push(200, fixture_text("ping_targets_started.xml"))
    assert wait_until(lambda: len(session.targets) == 3)
    assert sorted(client.attached) == sorted(["old-target", SERVER_TARGET, CLIENT_TARGET])

    client.targets = [target for target in client.targets if target["id"] != SERVER_TARGET]
    client.push(200, fixture_text("ping_target_quit.xml"))
    assert wait_until(lambda: len(session.targets) == 2)
    assert SERVER_TARGET not in [target["id"] for target in session.targets]


def test_unregistered_ui_answers_are_tolerated(start_session):
    client = ScriptedClient(targets=[{"id": "target-1"}])
    client.fail_targets = 3
    session = start_session(client)

    assert session.wait_for_target(3) == "target-1"


def test_wait_for_target_times_out_without_targets(start_session):
    session = start_session(ScriptedClient())

    assert session.wait_for_target(0.2) is None


def test_stop_goes_to_stopped_target_not_to_first_one(start_session):
    client = ScriptedClient(targets=[{"id": "first-target"}, {"id": SERVER_TARGET}])
    client.push(200, STOP_BP)
    session = start_session(client)
    assert session.wait_for_stop(3)[0] == "stopped"

    session.continue_execution()

    assert client.steps == [(SERVER_TARGET, "Continue")]


# --- Инструменты MCP ---

def call_tool(name, arguments=None):
    return server.process_jsonrpc_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    )


def tool_payload(response):
    return json.loads(response["result"]["content"][0]["text"])


@pytest.fixture
def active(start_session, monkeypatch):
    client = ScriptedClient()
    session = start_session(client)
    monkeypatch.setattr(server, "ACTIVE_SESSION", session)
    return session, client


def test_wait_for_stop_tool_requires_session(monkeypatch):
    monkeypatch.setattr(server, "ACTIVE_SESSION", None)

    assert call_tool("onec_wait_for_stop")["result"]["isError"] is True


def test_wait_for_stop_tool_returns_stack(active):
    _, client = active
    client.push(200, STOP_BP)

    payload = tool_payload(call_tool("onec_wait_for_stop", {"timeout_sec": 3}))

    assert payload["stopped"] is True
    assert payload["target_id"] == SERVER_TARGET
    assert payload["stop_by_breakpoint"] is True
    assert payload["frames"][0]["object_id"] == TOP_MODULE
    assert payload["raw_stack"] == STOP_BP


def test_wait_for_stop_tool_timeout(active):
    response = call_tool("onec_wait_for_stop", {"timeout_sec": 0.2})

    assert "isError" not in response["result"]
    payload = tool_payload(response)
    assert payload["stopped"] is False
    assert payload["reason"] == "timeout"


@pytest.mark.parametrize("value", [500, -1, "10"])
def test_wait_for_stop_tool_rejects_bad_timeout(active, value):
    response = call_tool("onec_wait_for_stop", {"timeout_sec": value})

    assert response["error"]["code"] == -32602


def test_call_stack_tool_follows_stop_state(active):
    _, client = active
    assert tool_payload(call_tool("onec_get_call_stack"))["status"] == "running"

    client.push(200, STOP_BP)
    assert tool_payload(call_tool("onec_wait_for_stop", {"timeout_sec": 3}))["stopped"] is True
    stack = tool_payload(call_tool("onec_get_call_stack"))
    assert stack["status"] == "stopped"
    assert stack["frames"][0]["line"] == 213
    assert stack["raw_stack"] == STOP_BP

    assert tool_payload(call_tool("onec_continue"))["status"] == 200
    assert tool_payload(call_tool("onec_get_call_stack"))["status"] == "running"


# --- Уведомления ---

@pytest.fixture
def notifications(monkeypatch):
    received = []
    monkeypatch.setattr(server, "_min_log_level", "info")
    server.add_notification_sink(received.append)
    yield received
    server.remove_notification_sink(received.append)


def test_stop_is_announced_to_notification_sinks(start_session, notifications):
    client = ScriptedClient()
    session = start_session(client)
    session.add_stop_listener(server._notify_stop)

    client.push(200, STOP_BP)

    assert wait_until(lambda: len(notifications) == 1)
    message = notifications[0]
    assert message["method"] == "notifications/message"
    assert "id" not in message
    assert message["params"]["level"] == "info"
    assert message["params"]["data"]["event"] == "stopped"
    assert message["params"]["data"]["frames"][0]["line"] == 213


def test_log_level_above_info_mutes_stop_notifications(notifications):
    response = server.process_jsonrpc_request(
        {"jsonrpc": "2.0", "id": 1, "method": "logging/setLevel", "params": {"level": "error"}}
    )
    assert response["result"] == {}

    server._notify_stop({"target_id": "t", "frames": []})

    assert notifications == []


def test_logging_capability_and_level_validation():
    init = server.process_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    bad = server.process_jsonrpc_request(
        {"jsonrpc": "2.0", "id": 2, "method": "logging/setLevel", "params": {"level": "loud"}}
    )

    assert "logging" in init["result"]["capabilities"]
    assert bad["error"]["code"] == -32602


def test_stop_notification_reaches_sse_stream(monkeypatch):
    monkeypatch.setattr(server, "_min_log_level", "info")
    http_server = create_http_server("127.0.0.1", 0, keepalive_seconds=1)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    port = http_server.server_address[1]
    try:
        init = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        init.request("POST", "/mcp", body.encode("utf-8"), {"Content-Type": "application/json"})
        init_response = init.getresponse()
        init_response.read()
        mcp_id = init_response.getheader("Mcp-Session-Id")
        init.close()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/mcp", headers={"Accept": "text/event-stream", "Mcp-Session-Id": mcp_id})
        stream = conn.getresponse()
        assert stream.status == 200
        assert wait_until(lambda: http_server.sessions.is_streaming(mcp_id))

        server._notify_stop({"target_id": SERVER_TARGET, "target_type": "Server", "stop_by_breakpoint": True, "frames": []})

        line = stream.fp.readline().decode("utf-8")
        assert line.startswith("data:")
        message = json.loads(line[len("data:"):].strip())
        assert message["method"] == "notifications/message"
        assert message["params"]["data"]["target_id"] == SERVER_TARGET
        conn.close()
    finally:
        http_server.shutdown()
        http_server.server_close()

    assert http_server.notification_sink not in server._notification_sinks
