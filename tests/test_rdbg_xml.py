# -*- coding: utf-8 -*-
"""Сборка XML-запросов RDBG без обращения к серверу отладки.

Ответы dbgs здесь синтетические: образцов реального сервера в репозитории нет.
"""

import uuid
import xml.etree.ElementTree as ET

import pytest

import onec_debug.rdbg as rdbg
from onec_debug.rdbg import DEFAULT_MODULE_PROP_ID, RdbgClient, RdbgUnavailableError, _esc


class FakeResponse:
    def __init__(self, body, headers=None):
        self._body = body
        self.headers = headers or {}
        self.status = 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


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


def test_request_is_utf8_and_declaration_matches(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        return FakeResponse(b"<response/>", {"Content-Type": "application/xml; charset=utf-8"})

    monkeypatch.setattr(rdbg.urllib.request, "urlopen", fake_urlopen)

    status, _ = RdbgClient().attach_debug_ui("Бухгалтерия", str(uuid.uuid4()))

    request = captured["request"]
    body = request.data.decode("utf-8")
    assert status == 200
    assert body.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert "Бухгалтерия" in body
    assert request.get_header("Content-type") == "application/xml; charset=utf-8"


def test_response_bom_is_stripped_and_parsable(monkeypatch):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<response xmlns="http://v8.1c.ru/8.3/debugger/debugBaseData" '
        'xmlns:debugRDBGRequestResponse="http://v8.1c.ru/8.3/debugger/debugRDBGRequestResponse">'
        "<debugRDBGRequestResponse:result>registered</debugRDBGRequestResponse:result>"
        "</response>"
    )
    body = b"\xef\xbb\xbf" + xml.encode("utf-8")

    def fake_urlopen(request, timeout=None):
        return FakeResponse(body, {"Content-Type": "application/xml; charset=utf-8"})

    monkeypatch.setattr(rdbg.urllib.request, "urlopen", fake_urlopen)

    status, text = RdbgClient().attach_debug_ui("acc", str(uuid.uuid4()))

    assert status == 200
    assert not text.startswith("\ufeff")
    assert "registered" in text
    ET.fromstring(text)


def test_targets_are_parsed_from_bom_response(monkeypatch):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<response xmlns="http://v8.1c.ru/8.3/debugger/debugRDBGRequestResponse">'
        "<target><id><id>11111111-1111-1111-1111-111111111111</id>"
        "<userName>Пользователь</userName></id></target>"
        "</response>"
    )
    body = b"\xef\xbb\xbf" + xml.encode("utf-8")

    def fake_urlopen(request, timeout=None):
        return FakeResponse(body, {"Content-Type": "application/xml; charset=utf-8"})

    monkeypatch.setattr(rdbg.urllib.request, "urlopen", fake_urlopen)

    targets = RdbgClient().get_dbg_targets("acc", "ui-1")

    assert len(targets) == 1
    assert targets[0]["userName"] == "Пользователь"
