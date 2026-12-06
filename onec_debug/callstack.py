# -*- coding: utf-8 -*-
"""Разбор событий отладчика из ответа pingDebugUIParams.

Формат снят с dbgs 8.3.27.2342, образцы лежат в tests/fixtures/ping_stop_*.xml.
В ответе идут элементы result с полем cmdID: targetStarted, targetQuit,
callStackFormed и другие. У события останова (callStackFormed) внутри —
описание цели и кадры callStack в порядке от нижнего к верхнему; имена
модулей (presentation) закодированы base64.
"""

import base64
import binascii
import xml.etree.ElementTree as ET
from typing import Any, Dict, List

STOP_EVENT = "callStackFormed"
TARGET_STARTED = "targetStarted"
TARGET_QUIT = "targetQuit"


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _decode_text(value) -> str:
    """Декодирует текст из base64; если это не base64, возвращает его как есть."""
    compact = "".join((value or "").split())
    if not compact:
        return ""
    try:
        return base64.b64decode(compact, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return (value or "").strip()


def _parse_frame(elem) -> Dict[str, Any]:
    frame: Dict[str, Any] = {"object_id": "", "property_id": "", "line": 0, "presentation": ""}
    for child in elem:
        name = _local(child.tag)
        text = (child.text or "").strip()
        if name == "moduleID":
            for part in child:
                part_name = _local(part.tag)
                part_text = (part.text or "").strip()
                if part_name == "objectID":
                    frame["object_id"] = part_text
                elif part_name == "propertyID":
                    frame["property_id"] = part_text
                elif part_name == "extensionName" and part_text:
                    frame["extension"] = part_text
        elif name == "lineNo":
            try:
                frame["line"] = int(text)
            except ValueError:
                frame["line"] = 0
        elif name == "presentation":
            frame["presentation"] = _decode_text(child.text)
    return frame


def _parse_target(elem) -> Dict[str, str]:
    target: Dict[str, str] = {}
    for child in elem:
        text = (child.text or "").strip()
        if text:
            target[_local(child.tag)] = text
    return target


def parse_debug_events(xml_text: str) -> List[Dict[str, Any]]:
    """Возвращает события из ответа pingDebugUIParams.

    Каждое событие — словарь: cmd (имя события), target (поля цели, в том числе
    id и targetType), stop_by_breakpoint и frames — кадры стека от верхнего
    к нижнему. Пустой или невалидный текст даёт пустой список.
    """
    text = (xml_text or "").lstrip("\ufeff").strip()
    if not text:
        return []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    events: List[Dict[str, Any]] = []
    for result in root:
        if _local(result.tag) != "result":
            continue
        event: Dict[str, Any] = {"cmd": "", "target": {}, "frames": [], "stop_by_breakpoint": False}
        bottom_up = []
        for child in result:
            name = _local(child.tag)
            if name == "cmdID":
                event["cmd"] = (child.text or "").strip()
            elif name == "targetID":
                event["target"] = _parse_target(child)
            elif name == "callStack":
                bottom_up.append(_parse_frame(child))
            elif name == "stopByBP":
                event["stop_by_breakpoint"] = (child.text or "").strip().lower() == "true"
        if not event["cmd"]:
            continue
        event["frames"] = list(reversed(bottom_up))
        events.append(event)
    return events


def parse_call_stack(xml_text: str) -> List[Dict[str, Any]]:
    """Кадры (от верхнего к нижнему) первого события останова в ответе сервера."""
    for event in parse_debug_events(xml_text):
        if event["cmd"] == STOP_EVENT:
            return event["frames"]
    return []
