# -*- coding: utf-8 -*-
"""Командная строка запуска клиента 1С и вывод списка баз."""

import time

import pytest

import onec_debug.cli as cli
import onec_debug.debug_session as debug_session
from onec_debug.debug_session import DebugSession, build_client_command
from onec_debug.detector import BaseInfo, PlatformInfo

URL = "http://127.0.0.1:1550"
EXE = r"C:\1c\bin\1cv8c.exe"

SERVER_BASE = BaseInfo(
    "scenario",
    'Srvr="localhost";Ref="scenario";',
    False,
    "scenario",
    r'/S"localhost:1541\scenario"',
    server_host="localhost:1541",
    server_ref="scenario",
)
FILE_BASE = BaseInfo(
    "demo",
    r'File="C:\My Bases\demo";',
    True,
    "DefAlias",
    r'/F"C:\My Bases\demo"',
    file_path=r"C:\My Bases\demo",
)


def test_windows_command_is_plain_string_without_escaped_quotes():
    cmd = build_client_command(EXE, SERVER_BASE, "Администратор", "", URL, windows=True)

    assert cmd == (
        r'"C:\1c\bin\1cv8c.exe" ENTERPRISE /S"localhost:1541\scenario" /N"Администратор" '
        "/DEBUG -http /DEBUGGERURL http://127.0.0.1:1550 /DisableStartupMessages"
    )
    assert '\\"' not in cmd


def test_windows_file_base_with_spaces_and_password():
    cmd = build_client_command(EXE, FILE_BASE, "Иванов", "secret", URL, windows=True)

    assert r'/F"C:\My Bases\demo"' in cmd
    assert '/N"Иванов" /P"secret"' in cmd


def test_windows_strips_trailing_backslash_of_path():
    base = BaseInfo("demo", "x", True, "DefAlias", "x", file_path="C:\\Bases\\demo\\")

    cmd = build_client_command(EXE, base, "", "", URL, windows=True)

    assert r'/F"C:\Bases\demo" /DEBUG' in cmd
    assert "/N" not in cmd


def test_posix_command_is_argv_without_quotes():
    cmd = build_client_command("/opt/1cv8/1cv8c", SERVER_BASE, "Администратор", "pwd", URL, windows=False)

    assert cmd[:5] == ["/opt/1cv8/1cv8c", "ENTERPRISE", "/Slocalhost:1541\\scenario", "/NАдминистратор", "/Ppwd"]
    assert cmd[5:] == ["/DEBUG", "-http", "/DEBUGGERURL", URL, "/DisableStartupMessages"]
    assert not any('"' in item for item in cmd)


def test_address_falls_back_to_launch_arg():
    base = BaseInfo("acc", "x", False, "acc", r'/S"srv:2541\acc"')

    cmd = build_client_command(EXE, base, "", "", URL, windows=True)

    assert r'/S"srv:2541\acc"' in cmd


@pytest.mark.parametrize(
    "user, password",
    [('Ad"min', ""), ("Admin", 'se"cret'), ("Ad\nmin", "")],
)
def test_quote_or_control_char_is_rejected(user, password):
    with pytest.raises(ValueError) as error:
        build_client_command(EXE, SERVER_BASE, user, password, URL, windows=True)

    assert "cret" not in str(error.value)


class RecordingClient:
    def attach_debug_ui(self, alias, ui_id):
        return 200, ""

    def set_auto_attach_settings(self, alias, ui_id):
        return 200, ""

    def detach_debug_ui(self, alias, ui_id):
        return 200, ""

    def get_dbg_targets(self, alias, ui_id):
        return []

    def ping_ui(self, alias, ui_id):
        time.sleep(0.02)
        return 204, ""


def make_session(tmp_path, monkeypatch, password=""):
    exe = tmp_path / "1cv8c.exe"
    exe.write_text("")
    platform = PlatformInfo("8.3.27.1", str(tmp_path), str(exe), None, None)
    launched = []
    monkeypatch.setattr(debug_session, "is_port_open", lambda host, port, timeout=0.5: True)
    monkeypatch.setattr(debug_session.subprocess, "Popen", lambda cmd, **kwargs: launched.append(cmd) or object())
    session = DebugSession(base=SERVER_BASE, platform=platform, dbgs_port=1550, password=password)
    session.client = RecordingClient()
    return session, launched, exe


def test_start_launches_client_with_unescaped_address(tmp_path, monkeypatch):
    monkeypatch.setattr(debug_session.sys, "platform", "win32")
    session, launched, exe = make_session(tmp_path, monkeypatch)

    session.start()
    session.stop()

    assert len(launched) == 1
    assert isinstance(launched[0], str)
    assert launched[0].startswith(f'"{exe}" ENTERPRISE /S"localhost:1541\\scenario" ')
    assert "/DEBUGGERURL http://127.0.0.1:1550" in launched[0]


def test_start_reports_unsafe_password_without_leaking_it(tmp_path, monkeypatch):
    session, launched, _ = make_session(tmp_path, monkeypatch, password='top"secret')

    with pytest.raises(RuntimeError) as error:
        session.start()

    assert launched == []
    assert "secret" not in str(error.value)


def test_cmd_list_prints_every_base(monkeypatch, capsys):
    bases = [BaseInfo(f"base-{n}", "c", False, f"base-{n}", "/S") for n in range(1, 4)]
    monkeypatch.setattr(cli, "list_known_bases", lambda: bases)

    code = cli.cmd_list(None)

    out = capsys.readouterr().out
    assert code == 0
    assert "Найдено баз 1С: 3" in out
    assert "[01] base-1" in out and "[02] base-2" in out and "[03] base-3" in out
