# -*- coding: utf-8 -*-
"""
Транспорт Streamable HTTP для MCP-сервера onec-debug.

Один адрес /mcp: POST — сообщения JSON-RPC, GET — поток SSE с событиями
сервера, DELETE — завершение сеанса MCP. Адрес /health — проверка живости.

Безопасность по умолчанию: привязка к 127.0.0.1, Bearer-токен из переменной
ONEC_DEBUG_MCP_TOKEN (обязателен при привязке не к локальному адресу),
проверка Origin (защита от DNS rebinding).
"""

import hmac
import json
import logging
import os
import queue
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from . import mcp_server

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
MAX_SESSIONS = 32
SESSION_IDLE_SECONDS = 60 * 60
KEEPALIVE_SECONDS = 20

LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


def _error(code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


class McpSession:
    """Сеанс транспорта MCP: один клиент, один возможный поток SSE."""

    def __init__(self, session_id: str):
        self.id = session_id
        self.last_used = time.monotonic()
        self.events: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=100)
        self.stream_taken = False
        self.closed = False

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def _put(self, message: Optional[str]) -> None:
        try:
            self.events.put_nowait(message)
        except queue.Full:
            try:
                self.events.get_nowait()
            except queue.Empty:
                pass
            try:
                self.events.put_nowait(message)
            except queue.Full:
                pass

    def send(self, message: str) -> None:
        if not self.closed:
            self._put(message)

    def close(self) -> None:
        self.closed = True
        self._put(None)


class SessionStore:
    """Хранилище сеансов MCP под блокировкой."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: Dict[str, McpSession] = {}

    def create(self) -> McpSession:
        with self._lock:
            self._evict_locked()
            while len(self._sessions) >= MAX_SESSIONS:
                oldest_id = min(self._sessions, key=lambda sid: self._sessions[sid].last_used)
                self._sessions.pop(oldest_id).close()
            session = McpSession(secrets.token_urlsafe(32))
            self._sessions[session.id] = session
            return session

    def get(self, session_id: Optional[str]) -> Optional[McpSession]:
        if not session_id:
            return None
        with self._lock:
            self._evict_locked()
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.close()
        return True

    def take_stream(self, session: McpSession) -> bool:
        with self._lock:
            if session.stream_taken or session.closed:
                return False
            session.stream_taken = True
            return True

    def release_stream(self, session: McpSession) -> None:
        with self._lock:
            session.stream_taken = False

    def is_streaming(self, session_id: Optional[str]) -> bool:
        with self._lock:
            session = self._sessions.get(session_id or "")
            return bool(session and session.stream_taken)

    def broadcast(self, payload: str) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.stream_taken:
                session.send(payload)

    def _evict_locked(self) -> None:
        now = time.monotonic()
        for session_id, session in list(self._sessions.items()):
            if now - session.last_used > SESSION_IDLE_SECONDS:
                self._sessions.pop(session_id)
                session.close()


class HttpConfig:
    """Настройки транспорта: токен, разрешённые Origin, интервал keepalive."""

    def __init__(
        self,
        token: str = "",
        allowed_origins: Optional[List[str]] = None,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
    ):
        self.token = token or ""
        self.allowed_origins = set(allowed_origins or [])
        self.keepalive_seconds = keepalive_seconds


class McpHttpHandler(BaseHTTPRequestHandler):
    """Обработчик Streamable HTTP."""

    server_version = "onec-debug-mcp"
    sys_version = ""

    # --- HTTP-методы ---

    def do_POST(self):
        if not self._check_path("/mcp"):
            return
        if not self._check_origin() or not self._check_auth():
            return

        content_type = (self.headers.get("Content-Type") or "").lower()
        if not content_type.startswith("application/json"):
            return self._send_json(415, _error(-32600, "Ожидается Content-Type: application/json"))

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return self._send_json(411, _error(-32600, "Не указан Content-Length"))
        try:
            length = int(raw_length)
        except ValueError:
            return self._send_json(400, _error(-32600, "Некорректный Content-Length"))
        if length < 0:
            return self._send_json(400, _error(-32600, "Некорректный Content-Length"))
        if length > MAX_BODY_BYTES:
            self._drain(length)
            self.close_connection = True
            return self._send_json(413, _error(-32600, f"Тело запроса больше {MAX_BODY_BYTES} байт"))

        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        try:
            payload = json.loads(body) if body.strip() else None
        except json.JSONDecodeError:
            payload = None
            parse_failed = True
        else:
            parse_failed = not body.strip()

        if parse_failed:
            return self._send_json(400, _error(-32700, "Не удалось разобрать JSON"))

        is_initialize = isinstance(payload, dict) and payload.get("method") == "initialize"

        if is_initialize:
            if "id" not in payload:
                return self._send_json(400, _error(-32600, "initialize должен быть запросом с id"))
            session = self.server.sessions.create()
        else:
            session = self.server.sessions.get(self.headers.get("Mcp-Session-Id"))
            if session is None:
                if not self.headers.get("Mcp-Session-Id"):
                    return self._send_json(400, _error(-32600, "Не указан заголовок Mcp-Session-Id"))
                return self._send_json(404, _error(-32600, "Неизвестный сеанс MCP"))
            if not self._check_protocol_version():
                return

        response = mcp_server.handle_raw_message(body)
        session.touch()

        if response is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        out = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        if is_initialize:
            self.send_header("Mcp-Session-Id", session.id)
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send_json(200, {"status": "ok", "service": "1c-debug-mcp"})
        if path != "/mcp":
            return self._send_json(404, _error(-32600, "Не найдено"))
        if not self._check_origin() or not self._check_auth():
            return
        return self._stream_events()

    def do_DELETE(self):
        if not self._check_path("/mcp"):
            return
        if not self._check_origin() or not self._check_auth():
            return

        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            return self._send_json(400, _error(-32600, "Не указан заголовок Mcp-Session-Id"))
        if not self.server.sessions.delete(session_id):
            return self._send_json(404, _error(-32600, "Неизвестный сеанс MCP"))

        self.send_response(204)
        self.end_headers()

    def do_PUT(self):
        self._method_not_allowed()

    do_PATCH = do_PUT
    do_OPTIONS = do_PUT

    def do_HEAD(self):
        self._method_not_allowed()

    # --- Проверки ---

    def _check_path(self, expected: str) -> bool:
        if urlparse(self.path).path != expected:
            self._send_json(404, _error(-32600, "Не найдено"))
            return False
        return True

    def _method_not_allowed(self):
        if urlparse(self.path).path != "/mcp":
            return self._send_json(404, _error(-32600, "Не найдено"))
        self._send_json(405, _error(-32600, "Метод не поддерживается"), {"Allow": "POST, GET, DELETE"})

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        if origin in self.server.config.allowed_origins:
            return True
        host = urlparse(origin).hostname
        if host in LOOPBACK_HOSTS:
            return True
        self._send_json(403, _error(-32002, f"Запрещённый Origin: {origin}"))
        return False

    def _check_auth(self) -> bool:
        token = self.server.config.token
        if not token:
            return True
        header = self.headers.get("Authorization") or ""
        if hmac.compare_digest(header, f"Bearer {token}"):
            return True
        self._send_json(
            401,
            _error(-32001, "Требуется заголовок Authorization: Bearer <токен>"),
            {"WWW-Authenticate": "Bearer"},
        )
        return False

    def _check_protocol_version(self) -> bool:
        version = self.headers.get("MCP-Protocol-Version")
        if version and version not in mcp_server.SUPPORTED_PROTOCOL_VERSIONS:
            self._send_json(400, _error(-32600, f"Неподдерживаемая версия протокола: {version}"))
            return False
        return True

    # --- Поток SSE ---

    def _stream_events(self):
        accept = (self.headers.get("Accept") or "").lower()
        if "text/event-stream" not in accept:
            return self._send_json(406, _error(-32600, "Ожидается Accept: text/event-stream"))

        session = self.server.sessions.get(self.headers.get("Mcp-Session-Id"))
        if session is None:
            if not self.headers.get("Mcp-Session-Id"):
                return self._send_json(400, _error(-32600, "Не указан заголовок Mcp-Session-Id"))
            return self._send_json(404, _error(-32600, "Неизвестный сеанс MCP"))

        if not self.server.sessions.take_stream(session):
            return self._send_json(409, _error(-32600, "Для сеанса уже открыт поток событий"))

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.flush()

            while not session.closed:
                try:
                    message = session.events.get(timeout=self.server.config.keepalive_seconds)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if message is None:
                    break
                self.wfile.write(f"data: {message}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.sessions.release_stream(session)

    # --- Ответы ---

    def _drain(self, length: int) -> None:
        """Дочитывает тело, чтобы клиент получил ответ на слишком большой запрос."""
        remaining = min(length, 4 * MAX_BODY_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _send_json(self, status: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, code="-", size="-"):  # noqa: ARG002
        logger.info("%s %s -> %s", self.command, urlparse(self.path).path, code)

    def log_message(self, *args):
        # Полное журналирование BaseHTTPRequestHandler не нужно: журнал пишется в log_request.
        pass


class McpHttpServer(ThreadingHTTPServer):
    """HTTP-сервер MCP: при закрытии снимает подписку на серверные уведомления."""

    daemon_threads = True

    def server_close(self):
        sink = getattr(self, "notification_sink", None)
        if sink is not None:
            mcp_server.remove_notification_sink(sink)
        super().server_close()


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    token: str = "",
    allowed_origins: Optional[List[str]] = None,
    keepalive_seconds: float = KEEPALIVE_SECONDS,
) -> ThreadingHTTPServer:
    """Создаёт HTTP-сервер MCP (не запускает его)."""
    server = McpHttpServer((host, port), McpHttpHandler)
    server.config = HttpConfig(token, allowed_origins, keepalive_seconds)
    server.sessions = SessionStore()

    def sink(message: Dict[str, Any]) -> None:
        server.sessions.broadcast(json.dumps(message, ensure_ascii=False))

    # Остановы отладки уходят во все открытые потоки SSE.
    server.notification_sink = sink
    mcp_server.add_notification_sink(sink)
    return server


def broadcast(server: ThreadingHTTPServer, message: Dict[str, Any]) -> None:
    """Отправляет сообщение во все открытые потоки SSE."""
    server.sessions.broadcast(json.dumps(message, ensure_ascii=False))


def _is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


def _read_allowed_origins() -> List[str]:
    raw = os.environ.get("ONEC_DEBUG_MCP_ALLOWED_ORIGINS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def run_http_mcp_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    token: Optional[str] = None,
    allowed_origins: Optional[List[str]] = None,
) -> int:
    """Запускает HTTP MCP сервер. Возвращает код завершения."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    if token is None:
        token = os.environ.get("ONEC_DEBUG_MCP_TOKEN", "")
    if allowed_origins is None:
        allowed_origins = _read_allowed_origins()

    if not _is_loopback(host) and not token:
        print(
            f"Отказ: адрес {host} не локальный, а токен не задан. "
            "Задайте переменную ONEC_DEBUG_MCP_TOKEN.",
            file=sys.stderr,
        )
        return 2

    try:
        server = create_http_server(host, port, token, allowed_origins)
    except OSError as exc:
        print(f"Не удалось запустить сервер на {host}:{port}: {exc}", file=sys.stderr)
        return 2

    state = "включён" if token else "выключен"
    print(f"onec-debug MCP HTTP server: http://{host}:{port}/mcp (токен: {state})", file=sys.stderr)
    if not _is_loopback(host):
        print("Внимание: сервер доступен по сети", file=sys.stderr)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("MCP HTTP server stopped.", file=sys.stderr)
    finally:
        server.server_close()
        mcp_server.stop_active_session()

    return 0
