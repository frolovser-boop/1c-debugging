# -*- coding: utf-8 -*-
"""Жизненный цикл сеанса отладки: параметры, очистка при сбое, блокировка, пароль."""

import json
import threading
import time

import pytest

import onec_debug.cli as cli
import onec_debug.mcp_server as server
from onec_debug.detector import BaseInfo, BaseResolveError
from onec_debug.rdbg import RdbgUnavailableError

BASE = BaseInfo("demo", r'File="C:\Bases\demo";', True, "DefAlias", r'/F"C:\Bases\demo"')


class FakeClient:
    def get_dbg_targets(self, alias, ui_id):
        return [{"id": "target-1"}]


class UnavailableClient:
    def get_dbg_targets(self, alias, ui_id):
        raise RdbgUnavailableError("Сервер отладки недоступен: 10.0.0.5:1600")


class FakeSession:
    instances = []
    fail_start = False
    fail_wait = False
    wait_seconds = 0.0
    target = "target-1"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.base = kwargs["base"]
        self.alias = kwargs.get("alias") or kwargs["base"].alias
        self.ui_id = "ui-1"
        self.active_target_id = "target-1"
        self.is_active = False
        self.stop_calls = 0
        self.start_calls = []
        self.client = FakeClient()
        FakeSession.instances.append(self)

    def start(self, launch_client=True):
        self.start_calls.append(launch_client)
        if FakeSession.fail_start:
            self.is_active = True
            raise RuntimeError("dbgs не поднялся")
        self.is_active = True
        return True

    def wait_for_target(self, timeout_sec=15):
        if FakeSession.wait_seconds:
            time.sleep(FakeSession.wait_seconds)
        if FakeSession.fail_wait:
            raise RdbgUnavailableError("Сервер отладки недоступен: 127.0.0.1:1572")
        return FakeSession.target

    def stop(self):
        self.stop_calls += 1
        self.is_active = False


@pytest.fixture
def fake(monkeypatch):
    FakeSession.instances = []
    FakeSession.fail_start = False
    FakeSession.fail_wait = False
    FakeSession.wait_seconds = 0.0
    FakeSession.target = "target-1"
    monkeypatch.setattr(server, "DebugSession", FakeSession)
    monkeypatch.setattr(server, "ACTIVE_SESSION", None)
    monkeypatch.setattr(server, "resolve_base", lambda identifier: BASE)
    return FakeSession


def call_tool(name, arguments):
    return server.process_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )


def tool_text(response):
    return response["result"]["content"][0]["text"]


def test_start_passes_parameters(fake):
    response = call_tool(
        "onec_start_debugging",
        {"base": "demo", "dbgs_host": "10.0.0.5", "dbgs_port": 1600, "launch_client": False, "alias": "custom"},
    )

    payload = json.loads(tool_text(response))
    assert payload["launched"] is False
    assert payload["dbgs"] == "10.0.0.5:1600"
    session = fake.instances[-1]
    assert session.kwargs["dbgs_host"] == "10.0.0.5"
    assert session.kwargs["dbgs_port"] == 1600
    assert session.kwargs["alias"] == "custom"
    assert session.kwargs["auto_manage_dbgs"] is False
    assert session.start_calls == [False]


def test_start_failure_stops_session_and_clears_active(fake):
    fake.fail_start = True

    response = call_tool("onec_start_debugging", {"base": "demo"})

    assert response["result"]["isError"] is True
    assert fake.instances[-1].stop_calls == 1
    assert server.ACTIVE_SESSION is None


def test_second_start_stops_previous(fake):
    call_tool("onec_start_debugging", {"base": "demo"})
    first = fake.instances[-1]
    call_tool("onec_start_debugging", {"base": "demo"})
    second = fake.instances[-1]

    assert first.stop_calls == 1
    assert server.ACTIVE_SESSION is second


def test_start_without_target_is_not_error(fake):
    fake.target = None

    response = call_tool("onec_start_debugging", {"base": "demo"})

    assert "isError" not in response["result"]
    assert json.loads(tool_text(response))["target_id"] is None


def test_wait_failure_keeps_session(fake):
    fake.fail_wait = True

    response = call_tool("onec_start_debugging", {"base": "demo"})

    assert "isError" not in response["result"]
    assert json.loads(tool_text(response))["target_id"] is None
    assert server.ACTIVE_SESSION is fake.instances[-1]


@pytest.mark.parametrize("port", [0, 70000, -1])
def test_invalid_dbgs_port_rejected(fake, port):
    response = call_tool("onec_start_debugging", {"base": "demo", "dbgs_port": port})

    assert response["error"]["code"] == -32602


def test_password_from_environment(fake, monkeypatch):
    monkeypatch.setenv("ONEC_DEBUG_PASSWORD", "env-secret")

    response = call_tool("onec_start_debugging", {"base": "demo"})

    assert fake.instances[-1].kwargs["password"] == "env-secret"
    assert "env-secret" not in json.dumps(response, ensure_ascii=False)


def test_password_argument_wins_over_environment(fake, monkeypatch):
    monkeypatch.setenv("ONEC_DEBUG_PASSWORD", "env-secret")

    call_tool("onec_start_debugging", {"base": "demo", "password": "arg-secret"})

    assert fake.instances[-1].kwargs["password"] == "arg-secret"


def test_concurrent_starts_leave_single_active(fake):
    results = []

    def worker():
        results.append(call_tool("onec_start_debugging", {"base": "demo"}))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert len(results) == 10
    assert all("result" in response for response in results)
    assert server.ACTIVE_SESSION is fake.instances[-1]
    for session in fake.instances[:-1]:
        assert session.stop_calls >= 1


def test_stop_during_wait_returns_fast(fake):
    fake.wait_seconds = 2.0
    thread = threading.Thread(target=lambda: call_tool("onec_start_debugging", {"base": "demo"}))
    thread.start()

    deadline = time.time() + 2
    while server.ACTIVE_SESSION is None and time.time() < deadline:
        time.sleep(0.02)
    assert server.ACTIVE_SESSION is not None

    started = time.time()
    response = call_tool("onec_stop_debugging", {})
    elapsed = time.time() - started

    assert json.loads(tool_text(response))["status"] == "stopped"
    assert elapsed < 1.0
    thread.join(timeout=5)


def test_get_targets_reports_unavailable_server(fake):
    call_tool("onec_start_debugging", {"base": "demo"})
    fake.instances[-1].client = UnavailableClient()

    response = call_tool("onec_get_targets", {})

    assert response["result"]["isError"] is True
    assert "10.0.0.5:1600" in tool_text(response)


def test_unknown_base_returns_tool_error(fake, monkeypatch):
    def raise_error(identifier):
        raise BaseResolveError("База не найдена: 'nope'")

    monkeypatch.setattr(server, "resolve_base", raise_error)

    response = call_tool("onec_start_debugging", {"base": "nope"})

    assert response["result"]["isError"] is True
    assert "не найдена" in tool_text(response)


def test_cmd_test_fails_without_platform(monkeypatch, capsys):
    monkeypatch.setattr(cli, "detect_platform", lambda: None)
    monkeypatch.setattr(cli, "list_known_bases", lambda: [])

    code = cli.cmd_test(None)

    output = capsys.readouterr().out
    assert code == 1
    assert "Всё готово к работе" not in output


def test_wait_for_target_tolerates_unregistered_ui(monkeypatch):
    import onec_debug.debug_session as debug_session

    monkeypatch.setattr(debug_session.time, "sleep", lambda seconds: None)

    session = debug_session.DebugSession.__new__(debug_session.DebugSession)
    session.alias = "scenario"
    session.ui_id = "ui-1"
    session._targets = []
    session._active_target_id = None
    calls = {"targets": 0, "attach": None, "start": None}

    class FakeClient:
        def attach_debug_ui(self, alias, ui_id):
            calls["attach"] = (alias, ui_id)
            return 200, ""

        def get_dbg_targets(self, alias, ui_id):
            calls["targets"] += 1
            if calls["targets"] < 3:
                raise RdbgUnavailableError("Сервер отладки ответил кодом 400")
            return [{"id": "target-1"}]

        def attach_detach_targets(self, alias, ui_id, attach=None, detach=None):
            return 200, ""

        def start_target(self, target_id):
            calls["start"] = target_id
            return 200, ""

    session.client = FakeClient()

    target = session.wait_for_target(timeout_sec=5)

    assert target == "target-1"
    assert calls["targets"] == 3
    assert calls["start"] == "target-1"
    assert calls["attach"] == ("scenario", "ui-1")
