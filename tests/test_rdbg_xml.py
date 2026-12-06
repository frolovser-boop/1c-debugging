# -*- coding: utf-8 -*-
"""Сборка XML-запросов RDBG без обращения к серверу отладки.

Ответы dbgs здесь синтетические: образцов реального сервера в репозитории нет.
"""

import xml.etree.ElementTree as ET

import pytest

from onec_debug.rdbg import DEFAULT_MODULE_PROP_ID, RdbgClient, RdbgUnavailableError, _esc


class RecordingClient(RdbgClient):
    """Клиент, который запоминает запросы вместо отправки."""

    def __init__(self, status=200, response="<response/>"):
        super().__init__()
        self.calls = []
        self._status = status
        self._response = response

    def post(self, cmd, body, path="rdbg", dbgui=None, timeout=None):
        self.calls.append({"cmd": cmd, "body": body, "path": path, "dbgui": dbgui})
        return self._status, self._response


def _find_text(body, local_name):
    root = ET.fromstring(body)
    for elem in root.iter():
        if elem.tag.split("}")[-1] == local_name:
            return elem.text
    return None


def test_esc_escapes_special_chars():
    assert _esc('<a & "b">') == "&lt;a &amp; &quot;b&quot;&gt;"


def test_set_breakpoints_uses_default_property_id():
    client = RecordingClient()

    status, _ = client.set_breakpoints("acc", "ui-1", [{"object_id": "obj-1", "line": 7}])

    assert status == 200
    assert client.calls[0]["cmd"] == "setBreakpoints"
    body = client.calls[0]["body"]
    assert _find_text(body, "objectID") == "obj-1"
    assert _find_text(body, "line") == "7"
    assert _find_text(body, "propertyID") == DEFAULT_MODULE_PROP_ID


def test_set_breakpoints_uses_explicit_property_id():
    client = RecordingClient()

    client.set_breakpoints("acc", "ui-1", [{"object_id": "obj-1", "property_id": "prop-x", "line": 3}])

    assert _find_text(client.calls[0]["body"], "propertyID") == "prop-x"


def test_get_dbg_targets_parses_nested_id():
    response = """<?xml version="1.0" encoding="UTF-8"?>
<response xmlns="http://v8.1c.ru/8.3/debugger/debugRDBGRequestResponse">
  <target>
    <id>
      <id>11111111-1111-1111-1111-111111111111</id>
      <userName>Пользователь</userName>
    </id>
  </target>
</response>"""
    client = RecordingClient(response=response)

    targets = client.get_dbg_targets("acc", "ui-1")

    assert len(targets) == 1
    assert targets[0]["id"] == "11111111-1111-1111-1111-111111111111"
    assert targets[0]["userName"] == "Пользователь"


def test_get_dbg_targets_returns_empty_on_success_without_targets():
    client = RecordingClient(status=200, response="<response/>")

    assert client.get_dbg_targets("acc", "ui-1") == []


def test_get_dbg_targets_raises_when_server_errors():
    client = RecordingClient(status=500, response="<error/>")

    with pytest.raises(RdbgUnavailableError):
        client.get_dbg_targets("acc", "ui-1")


def test_get_dbg_targets_raises_when_server_unreachable():
    client = RecordingClient(status=0, response="NETWORK_ERROR: refused")

    with pytest.raises(RdbgUnavailableError) as exc:
        client.get_dbg_targets("acc", "ui-1")

    assert "127.0.0.1:1572" in str(exc.value)
