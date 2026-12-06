# -*- coding: utf-8 -*-
"""
Универсальный MCP-сервер (Model Context Protocol) для отладки 1С:Предприятия.
Поддерживает два режима транспорта:
1. stdio (JSON-RPC по стандартным потокам ввода/вывода) — для локальных агентов (Cursor, Claude Code, Cline, Hermes).
2. HTTP (порт /mcp) — для Docker-контейнеров, удалённых сервисов и сетевого взаимодействия.
"""

import json
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .debug_session import DebugSession
from .detector import BaseResolveError, list_known_bases, resolve_base
from .rdbg import RdbgUnavailableError

logger = logging.getLogger(__name__)

# Версии протокола MCP, которые понимает сервер. Первая в списке — самая новая.
SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]

ACTIVE_SESSION: Optional[DebugSession] = None

# _STATE_LOCK защищает ссылку на активный сеанс, _START_LOCK сериализует запуски.
_STATE_LOCK = threading.RLock()
_START_LOCK = threading.Lock()


def _get_active_session() -> Optional[DebugSession]:
    with _STATE_LOCK:
        return ACTIVE_SESSION


def _set_active_session(session: Optional[DebugSession]) -> None:
    global ACTIVE_SESSION

    with _STATE_LOCK:
        ACTIVE_SESSION = session


def _pop_active_session() -> Optional[DebugSession]:
    global ACTIVE_SESSION

    with _STATE_LOCK:
        session = ACTIVE_SESSION
        ACTIVE_SESSION = None
    return session


class ToolError(Exception):
    """Ошибка выполнения инструмента: клиент получает результат с isError."""


class InvalidParams(Exception):
    """Ошибка протокола: клиент получает error -32602."""


# --- Уведомления сервера (MCP logging) ---

LOG_LEVELS = ["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"]

_min_log_level = "info"
_SINKS_LOCK = threading.Lock()
_notification_sinks: List[Callable[[Dict[str, Any]], None]] = []
_STDOUT_LOCK = threading.Lock()


def add_notification_sink(sink: Callable[[Dict[str, Any]], None]) -> None:
    """Регистрирует получателя серверных уведомлений (stdout или потоки SSE)."""
    with _SINKS_LOCK:
        if sink not in _notification_sinks:
            _notification_sinks.append(sink)


def remove_notification_sink(sink: Callable[[Dict[str, Any]], None]) -> None:
    with _SINKS_LOCK:
        if sink in _notification_sinks:
            _notification_sinks.remove(sink)


def _emit_notification(message: Dict[str, Any]) -> None:
    with _SINKS_LOCK:
        sinks = list(_notification_sinks)
    for sink in sinks:
        try:
            sink(message)
        except Exception:
            logger.exception("Не удалось отправить уведомление")


def _notify_stop(stop: Dict[str, Any]) -> None:
    """Сообщает клиентам об останове стандартным уведомлением notifications/message."""
    if LOG_LEVELS.index("info") < LOG_LEVELS.index(_min_log_level):
        return
    _emit_notification({
        "jsonrpc": "2.0",
        "method": "notifications/message",
        "params": {
            "level": "info",
            "logger": "onec-debug",
            "data": {
                "event": "stopped",
                "target_id": stop.get("target_id"),
                "target_type": stop.get("target_type"),
                "stop_by_breakpoint": stop.get("stop_by_breakpoint"),
                "frames": stop.get("frames") or [],
            },
        },
    })


def _set_log_level(level: Any) -> Dict[str, Any]:
    global _min_log_level

    if level not in LOG_LEVELS:
        raise InvalidParams(f"Параметр 'level' должен быть одним из: {', '.join(LOG_LEVELS)}")
    _min_log_level = level
    return {}


def _write_stdout(message: Any) -> None:
    """Пишет одно сообщение JSON-RPC в stdout; запись защищена от гонки потоков."""
    line = json.dumps(message, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def get_tool_definitions() -> list:
    return [
        {
            "name": "onec_list_bases",
            "description": "Возвращает список всех зарегистрированных информационных баз 1С пользователя (из ibases.v8i) с типами (файловая / серверная) и параметрами подключения.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_start_debugging",
            "description": "Запускает автономный сеанс отладки 1С без Конфигуратора для указанной базы (по имени, пути к папке или строке подключения). В процессе сервера поддерживается один сеанс отладки: новый запуск останавливает предыдущий. Цели отладки (клиент и сервер) привязываются автоматически по мере появления; точки останова можно ставить сразу после запуска.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "base": {
                        "type": "string",
                        "description": (
                            "База 1С. Допустимые формы: точное имя из ibases.v8i; уникальная часть имени; "
                            "путь к каталогу файловой базы; строка соединения File=\"...\"; или "
                            "Srvr=\"...\";Ref=\"...\";; форма хост[:порт]\\\\имя. Пустое, неоднозначное "
                            "или неизвестное значение даёт ошибку."
                        )
                    },
                    "user": {
                        "type": "string",
                        "description": "Имя пользователя 1С (по умолчанию 'Администратор')",
                        "default": "Администратор"
                    },
                    "password": {
                        "type": "string",
                        "description": "Пароль пользователя 1С (если есть). Если не задан, берётся из ONEC_DEBUG_PASSWORD",
                        "default": ""
                    },
                    "thick_client": {
                        "type": "boolean",
                        "description": "Запускать толстый клиент (1cv8.exe) вместо тонкого (1cv8c.exe)",
                        "default": False
                    },
                    "dbgs_host": {
                        "type": "string",
                        "description": "Адрес сервера отладки (по умолчанию 127.0.0.1)",
                        "default": "127.0.0.1"
                    },
                    "dbgs_port": {
                        "type": "integer",
                        "description": "Порт сервера отладки (по умолчанию 1572). Для серверной базы, у которой отладка включена на сервере 1С, укажите порт dbgs кластера (обычно 1550): иначе серверный код отлаживаться не будет",
                        "default": 1572
                    },
                    "launch_client": {
                        "type": "boolean",
                        "description": "Запускать dbgs и клиент 1С; false — только подключиться к указанному серверу отладки",
                        "default": True
                    },
                    "alias": {
                        "type": "string",
                        "description": "Явный infoBaseAlias; по умолчанию вычисляется по базе"
                    }
                },
                "required": ["base"],
                "additionalProperties": False
            }
        },
        {
            "name": "onec_set_breakpoints",
            "description": "Устанавливает точки останова в конфигурации 1С. Вызов заменяет весь набор точек; пустой список снимает все. Значения object_id и property_id модуля можно взять из кадров стека (onec_wait_for_stop).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "breakpoints": {
                        "type": "array",
                        "description": "Список точек останова",
                        "items": {
                            "type": "object",
                            "properties": {
                                "object_id": {
                                    "type": "string",
                                    "description": "UUID модуля или объекта метаданных"
                                },
                                "line": {
                                    "type": "integer",
                                    "description": "Номер строки (начиная с 1)"
                                },
                                "property_id": {
                                    "type": "string",
                                    "description": "PropertyID вида модуля; берётся из кадра стека. По умолчанию — модуль управляемого приложения"
                                }
                            },
                            "required": ["object_id", "line"]
                        }
                    }
                },
                "required": ["breakpoints"],
                "additionalProperties": False
            }
        },
        {
            "name": "onec_get_targets",
            "description": "Возвращает список активных отладочных целей (сеансов/процессов 1С).",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_get_call_stack",
            "description": (
                "Возвращает стек вызовов последнего останова: кадры от верхнего к нижнему "
                "(object_id, property_id, line, presentation). Если цель не остановлена, "
                "возвращает status=running; останова ждите через onec_wait_for_stop."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_wait_for_stop",
            "description": (
                "Ждёт останова отладочной цели (точка останова или завершённый шаг) и возвращает "
                "цель и стек вызовов. Порядок работы: поставить точки (onec_set_breakpoints), "
                "выполнить действие в 1С, вызвать onec_wait_for_stop; после onec_continue или шага "
                "вызвать его снова. Истечение времени — не ошибка: вернётся stopped=false. "
                "У клиентов MCP бывает собственный предел времени на вызов инструмента "
                "(часто около 60 с), поэтому значение по умолчанию — 30 с."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "timeout_sec": {
                        "type": "number",
                        "description": "Сколько секунд ждать: от 0 (проверить без ожидания) до 120",
                        "default": 30
                    }
                },
                "additionalProperties": False
            }
        },
        {
            "name": "onec_continue",
            "description": "Продолжает выполнение остановленного сеанса 1С (F5 / Continue). Следующий останов ждите через onec_wait_for_stop.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_over",
            "description": "Выполняет шаг через текущую строку (F10 / StepOver). Новое место останова возвращает onec_wait_for_stop.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_into",
            "description": "Выполняет шаг с заходом в процедуру/функцию (F11 / StepInto). Новое место останова возвращает onec_wait_for_stop.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_out",
            "description": "Выполняет шаг выхода из текущей процедуры/функции (Shift+F11 / StepOut). Новое место останова возвращает onec_wait_for_stop.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_stop_debugging",
            "description": "Останавливает активный сеанс отладки 1С и завершает процесс клиента.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        }
    ]


def _require_session() -> DebugSession:
    session = _get_active_session()
    if not session or not session.is_active:
        raise ToolError("Нет активного сеанса отладки. Сначала вызовите onec_start_debugging.")
    return session


def _stop_payload(stop: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "stopped": True,
        "target_id": stop.get("target_id"),
        "target_type": stop.get("target_type"),
        "stop_by_breakpoint": stop.get("stop_by_breakpoint"),
        "frames": stop.get("frames") or [],
        "raw_stack": stop.get("raw_stack", ""),
    }


def handle_tool_call(name: str, arguments: Dict[str, Any]) -> Any:
    if name == "onec_list_bases":
        bases = list_known_bases()
        items = []
        for b in bases:
            items.append({
                "name": b.name,
                "type": "file" if b.is_file else "server",
                "connect": b.connect_str,
                "alias": b.alias,
                "launch_arg": b.launch_arg
            })
        return {"bases": items, "count": len(items)}

    elif name == "onec_start_debugging":
        base_id = arguments["base"]
        user = arguments.get("user", "Администратор")
        password = arguments.get("password") or os.environ.get("ONEC_DEBUG_PASSWORD", "")
        thick = arguments.get("thick_client", False)
        launch_client = arguments.get("launch_client", True)
        dbgs_host = arguments.get("dbgs_host", "127.0.0.1")
        dbgs_port = arguments.get("dbgs_port", 1572)
        alias = arguments.get("alias")

        if not isinstance(dbgs_port, int) or not 1 <= dbgs_port <= 65535:
            raise InvalidParams("Аргумент 'dbgs_port' должен быть числом от 1 до 65535")

        with _START_LOCK:
            previous = _pop_active_session()
            if previous is not None:
                try:
                    previous.stop()
                except Exception:
                    logger.exception("Не удалось остановить предыдущий сеанс отладки")

            try:
                base_info = resolve_base(base_id)
            except BaseResolveError as exc:
                raise ToolError(str(exc)) from exc

            session = None
            try:
                session = DebugSession(
                    base=base_info,
                    user=user,
                    password=password,
                    thick_client=thick,
                    dbgs_port=dbgs_port,
                    dbgs_host=dbgs_host,
                    alias=alias,
                    auto_manage_dbgs=launch_client,
                )
                session.add_stop_listener(_notify_stop)
                session.start(launch_client=launch_client)
            except Exception as exc:
                if session is not None:
                    try:
                        session.stop()
                    except Exception:
                        logger.exception("Не удалось остановить сеанс после сбоя запуска")
                logger.exception("Не удалось запустить сеанс отладки")
                raise ToolError(f"Не удалось запустить отладку: {exc}") from exc

            _set_active_session(session)

        try:
            target_id = session.wait_for_target(timeout_sec=60)
        except RdbgUnavailableError as exc:
            logger.warning("Сервер отладки недоступен: %s", exc)
            target_id = None

        if _get_active_session() is not session:
            return {
                "status": "stopped_during_start",
                "base": base_info.name,
                "message": "Сеанс отладки остановлен во время ожидания цели.",
            }

        return {
            "status": "started",
            "base": base_info.name,
            "type": "file" if base_info.is_file else "server",
            "alias": session.alias,
            "target_id": target_id,
            "dbgs": f"{dbgs_host}:{dbgs_port}",
            "launched": launch_client,
            "message": f"Сеанс отладки для базы '{base_info.name}' запущен."
        }

    elif name == "onec_set_breakpoints":
        session = _require_session()
        bps = arguments.get("breakpoints", [])
        status, resp = session.set_breakpoints(bps)
        return {"status": "ok" if status == 200 else "error", "http_status": status, "response": resp[:300]}

    elif name == "onec_get_targets":
        session = _require_session()
        try:
            targets = session.client.get_dbg_targets(session.alias, session.ui_id)
        except RdbgUnavailableError as exc:
            raise ToolError(str(exc)) from exc
        return {"targets": targets, "active_target_id": session.active_target_id}

    elif name == "onec_get_call_stack":
        session = _require_session()
        stop = session.current_stop
        if not stop:
            return {
                "status": "running",
                "stopped": False,
                "frames": [],
                "message": "Цель не остановлена. Дождитесь останова через onec_wait_for_stop.",
            }
        payload = _stop_payload(stop)
        payload["status"] = "stopped"
        return payload

    elif name == "onec_wait_for_stop":
        session = _require_session()
        timeout_sec = arguments.get("timeout_sec", 30)
        if not 0 <= timeout_sec <= 120:
            raise InvalidParams("Аргумент 'timeout_sec' должен быть от 0 до 120")
        started = time.monotonic()
        reason, stop = session.wait_for_stop(timeout_sec)
        if reason == "stopped":
            return _stop_payload(stop)
        return {"stopped": False, "reason": reason, "waited_sec": round(time.monotonic() - started, 1)}

    elif name == "onec_continue":
        session = _require_session()
        status, resp = session.continue_execution()
        return {"status": status, "response": resp[:200]}

    elif name == "onec_step_over":
        session = _require_session()
        status, resp = session.step_over()
        return {"status": status, "response": resp[:200]}

    elif name == "onec_step_into":
        session = _require_session()
        status, resp = session.step_into()
        return {"status": status, "response": resp[:200]}

    elif name == "onec_step_out":
        session = _require_session()
        status, resp = session.step_out()
        return {"status": status, "response": resp[:200]}

    elif name == "onec_stop_debugging":
        session = _pop_active_session()
        if session is None:
            return {"status": "idle", "message": "Активный сеанс не был запущен."}
        try:
            session.stop()
        except Exception as exc:
            raise ToolError(f"Не удалось остановить сеанс: {exc}") from exc
        return {"status": "stopped", "message": "Сеанс отладки успешно завершён."}

    else:
        raise ToolError(f"Неизвестный инструмент: {name}")


# --- Проверка аргументов по inputSchema ---

def _type_matches(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_value(path: str, spec: Dict[str, Any], value: Any) -> None:
    expected = spec.get("type")
    if expected and not _type_matches(value, expected):
        raise InvalidParams(f"Аргумент '{path}' должен быть типа {expected}")

    items = spec.get("items")
    if expected == "array" and isinstance(items, dict):
        for index, item in enumerate(value):
            _validate_value(f"{path}[{index}]", items, item)

    if expected == "object" and isinstance(value, dict):
        for name in spec.get("required", []):
            if name not in value:
                raise InvalidParams(f"В объекте '{path}' нет обязательного поля '{name}'")
        properties = spec.get("properties", {})
        for name, sub_spec in properties.items():
            if name in value:
                _validate_value(f"{path}.{name}", sub_spec, value[name])


def validate_arguments(tool_name: str, schema: Dict[str, Any], arguments: Any) -> None:
    """Проверяет аргументы инструмента по его inputSchema (без внешних библиотек)."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InvalidParams(f"Аргумент 'arguments' инструмента {tool_name} должен быть объектом")

    properties = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in arguments:
            raise InvalidParams(f"У инструмента {tool_name} нет обязательного аргумента '{name}'")

    if schema.get("additionalProperties") is False:
        extra = sorted(set(arguments) - set(properties))
        if extra:
            raise InvalidParams(f"Инструмент {tool_name} не принимает аргументы: {', '.join(extra)}")

    for name, value in arguments.items():
        _validate_value(name, properties.get(name, {}), value)


def _tool_result(text: str, is_error: bool = False) -> Dict[str, Any]:
    result: Dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def _call_tool(name: Any, arguments: Any) -> Dict[str, Any]:
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    tool = tools.get(name) if isinstance(name, str) else None
    if tool is None:
        raise InvalidParams(f"Неизвестный инструмент: {name}")

    validate_arguments(name, tool["inputSchema"], arguments)

    try:
        result = handle_tool_call(name, arguments if isinstance(arguments, dict) else {})
    except InvalidParams:
        raise
    except ToolError as exc:
        return _tool_result(str(exc), is_error=True)
    except Exception as exc:
        logger.exception("Сбой инструмента %s", name)
        return _tool_result(f"Ошибка выполнения {name}: {exc}", is_error=True)

    return _tool_result(json.dumps(result, ensure_ascii=False, indent=2))


# --- JSON-RPC 2.0 ---

def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _initialize(params: Dict[str, Any]) -> Dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}, "logging": {}},
        "serverInfo": {"name": "1c-debug", "version": __version__},
    }


def _handle_single(req: Any) -> Optional[Dict[str, Any]]:
    """Обрабатывает одно сообщение JSON-RPC. Возвращает ответ или None."""
    if not isinstance(req, dict):
        return _error(None, -32600, "Некорректный запрос JSON-RPC: ожидается объект")

    is_notification = "id" not in req

    if not isinstance(req.get("method"), str):
        if "result" in req or "error" in req:
            return None  # ответ клиента на запрос сервера — игнорируем
        return _error(req.get("id"), -32600, "Некорректный запрос JSON-RPC: нет метода")

    method = req["method"]
    req_id = req.get("id")
    params = req.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None if is_notification else _error(req_id, -32602, "Параметр 'params' должен быть объектом")

    try:
        if method == "initialize":
            result = _initialize(params)
        elif method == "ping":
            result = {}
        elif method in ("notifications/initialized", "notifications/cancelled"):
            return None
        elif method == "logging/setLevel":
            result = _set_log_level(params.get("level"))
        elif method == "tools/list":
            result = {"tools": get_tool_definitions()}
        elif method == "tools/call":
            result = _call_tool(params.get("name"), params.get("arguments"))
        else:
            if is_notification:
                return None
            return _error(req_id, -32601, f"Метод не найден: {method}")
    except InvalidParams as exc:
        return None if is_notification else _error(req_id, -32602, str(exc))
    except Exception as exc:
        logger.exception("Сбой при обработке метода %s", method)
        return None if is_notification else _error(req_id, -32603, f"Внутренняя ошибка сервера: {exc}")

    if is_notification:
        return None
    return _result(req_id, result)


def process_jsonrpc_request(req: Any) -> Any:
    """Обрабатывает разобранное сообщение (объект или пакет) и возвращает ответ."""
    if isinstance(req, list):
        if not req:
            return _error(None, -32600, "Пустой пакет JSON-RPC")
        responses = [response for response in (_handle_single(item) for item in req) if response is not None]
        return responses or None
    return _handle_single(req)


def handle_raw_message(raw: str) -> Any:
    """Разбирает строку и обрабатывает её как сообщение JSON-RPC."""
    try:
        req = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _error(None, -32700, f"Не удалось разобрать JSON: {exc.msg}")
    return process_jsonrpc_request(req)


# --- Транспорты ---

def stop_active_session() -> None:
    """Останавливает активный сеанс отладки, если он есть."""
    session = _pop_active_session()
    if session is None:
        return
    try:
        session.stop()
    except Exception:
        logger.exception("Не удалось остановить сеанс отладки")


def run_stdio_mcp_server():
    """Основной цикл обработки JSON-RPC MCP протокола через stdio."""
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    add_notification_sink(_write_stdout)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue

            resp = handle_raw_message(line)
            if resp is None:
                continue

            try:
                _write_stdout(resp)
            except (BrokenPipeError, OSError):
                logger.error("Не удалось записать ответ в stdout")
                break
    finally:
        remove_notification_sink(_write_stdout)
        stop_active_session()


def run_http_mcp_server(*args, **kwargs):
    """Запускает HTTP MCP сервер. Реализация — в onec_debug.http_transport."""
    from .http_transport import run_http_mcp_server as _run

    return _run(*args, **kwargs)
