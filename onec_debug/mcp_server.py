# -*- coding: utf-8 -*-
"""
Универсальный MCP-сервер (Model Context Protocol) для отладки 1С:Предприятия.
Поддерживает два режима транспорта:
1. stdio (JSON-RPC по стандартным потокам ввода/вывода) — для локальных агентов (Cursor, Claude Code, Cline, Hermes).
2. HTTP (порт /mcp) — для Docker-контейнеров, удалённых сервисов и сетевого взаимодействия.
"""

import json
import logging
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from . import __version__
from .detector import BaseResolveError, list_known_bases, resolve_base
from .session import DebugSession

logger = logging.getLogger(__name__)

# Версии протокола MCP, которые понимает сервер. Первая в списке — самая новая.
SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]

ACTIVE_SESSION: Optional[DebugSession] = None


class ToolError(Exception):
    """Ошибка выполнения инструмента: клиент получает результат с isError."""


class InvalidParams(Exception):
    """Ошибка протокола: клиент получает error -32602."""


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
            "description": "Запускает автономный сеанс отладки 1С без Конфигуратора для указанной базы (по имени, пути к папке или строке подключения).",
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
                        "description": "Пароль пользователя 1С (если есть)",
                        "default": ""
                    },
                    "thick_client": {
                        "type": "boolean",
                        "description": "Запускать толстый клиент (1cv8.exe) вместо тонкого (1cv8c.exe)",
                        "default": False
                    }
                },
                "required": ["base"],
                "additionalProperties": False
            }
        },
        {
            "name": "onec_set_breakpoints",
            "description": "Устанавливает точки останова в конфигурации 1С.",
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
                                    "description": "PropertyID модуля (по умолчанию стандартный модуль управляемого приложения)"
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
            "description": "Возвращает стек вызовов остановленного сеанса 1С.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_continue",
            "description": "Продолжает выполнение остановленного сеанса 1С (F5 / Continue).",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_over",
            "description": "Выполняет шаг через текущую строку (F10 / StepOver).",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_into",
            "description": "Выполняет шаг с заходом в процедуру/функцию (F11 / StepInto).",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        },
        {
            "name": "onec_step_out",
            "description": "Выполняет шаг выхода из текущей процедуры/функции (Shift+F11 / StepOut).",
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
    if not ACTIVE_SESSION or not ACTIVE_SESSION.is_active:
        raise ToolError("Нет активного сеанса отладки. Сначала вызовите onec_start_debugging.")
    return ACTIVE_SESSION


def handle_tool_call(name: str, arguments: Dict[str, Any]) -> Any:
    global ACTIVE_SESSION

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
        if ACTIVE_SESSION and ACTIVE_SESSION.is_active:
            ACTIVE_SESSION.stop()

        base_id = arguments["base"]
        user = arguments.get("user", "Администратор")
        password = arguments.get("password", "")
        thick = arguments.get("thick_client", False)

        try:
            base_info = resolve_base(base_id)
        except BaseResolveError as exc:
            raise ToolError(str(exc)) from exc
        session = DebugSession(
            base=base_info,
            user=user,
            password=password,
            thick_client=thick
        )
        session.start()
        target_id = session.wait_for_target(timeout_sec=15)
        ACTIVE_SESSION = session

        return {
            "status": "started",
            "base": base_info.name,
            "type": "file" if base_info.is_file else "server",
            "alias": base_info.alias,
            "target_id": target_id or "waiting_for_connection",
            "message": f"Сеанс отладки для базы '{base_info.name}' запущен."
        }

    elif name == "onec_set_breakpoints":
        session = _require_session()
        bps = arguments.get("breakpoints", [])
        status, resp = session.set_breakpoints(bps)
        return {"status": "ok" if status == 200 else "error", "http_status": status, "response": resp[:300]}

    elif name == "onec_get_targets":
        session = _require_session()
        targets = session.client.get_dbg_targets(session.base.alias, session.ui_id)
        return {"targets": targets, "active_target_id": session.active_target_id}

    elif name == "onec_get_call_stack":
        session = _require_session()
        status, resp = session.get_stack()
        return {"status": status, "stack": resp}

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
        if ACTIVE_SESSION:
            ACTIVE_SESSION.stop()
            ACTIVE_SESSION = None
            return {"status": "stopped", "message": "Сеанс отладки успешно завершён."}
        return {"status": "idle", "message": "Активный сеанс не был запущен."}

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
        "capabilities": {"tools": {}},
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

def run_stdio_mcp_server():
    """Основной цикл обработки JSON-RPC MCP протокола через stdio."""
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        resp = handle_raw_message(line)
        if resp is None:
            continue

        try:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            logger.error("Не удалось записать ответ в stdout")
            break


class McpHttpHandler(BaseHTTPRequestHandler):
    """HTTP обработчик для сетевого/Docker MCP взаимодействия."""

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(ln).decode("utf-8", errors="replace") if ln else ""
        try:
            if not body.strip():
                resp = _error(None, -32700, "Пустое тело запроса")
            else:
                resp = handle_raw_message(body)

            if resp is None:
                self.send_response(202)
                self.end_headers()
                return

            out = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        except Exception as e:
            err = json.dumps({"jsonrpc": "2.0", "error": {"code": -32603, "message": str(e)}}).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)

    def do_GET(self):
        if self.path in ("/", "/health"):
            data = b'{"status": "ok", "service": "1c-debug-mcp"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def run_http_mcp_server(host: str = "0.0.0.0", port: int = 8080):
    """Запускает HTTP MCP сервер (для Docker / удалённых агентов)."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    server = ThreadingHTTPServer((host, port), McpHttpHandler)
    print(f"onec-debug MCP HTTP server listening on http://{host}:{port}/mcp", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("MCP HTTP server stopped.", file=sys.stderr)
