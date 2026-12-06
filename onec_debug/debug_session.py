# -*- coding: utf-8 -*-
"""
Управление жизненным циклом сеанса отладки:
- Автозапуск и контроль сервера отладки (dbgs.exe).
- Регистрация интерфейса отладчика и запуск клиента 1С с параметрами отладки.
- Фоновый цикл событий: привязка целей, остановы, завершение целей.
- Точки останова, шаги, ожидание останова.
- Корректное завершение и освобождение ресурсов.

События отладки читает один фоновый поток сеанса (pingDebugUIParams — длинный
опрос, сервер отдаёт событие ровно один раз). Остальной код не опрашивает
сервер сам, а ждёт на условной переменной.
"""

import logging
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .callstack import STOP_EVENT, TARGET_QUIT, TARGET_STARTED, parse_debug_events
from .detector import BaseInfo, PlatformInfo, detect_platform
from .rdbg import RdbgClient, RdbgUnavailableError

logger = logging.getLogger(__name__)

# Как часто сверять список целей с сервером отладки (на случай пропущенных событий).
TARGET_REFRESH_SECONDS = 3.0


def _reject_unsafe(name: str, value: str) -> None:
    if '"' in value or any(ord(ch) < 32 for ch in value):
        raise ValueError(
            f"Параметр «{name}» содержит кавычку или управляющий символ: "
            "такое значение нельзя передать клиенту 1С в командной строке."
        )


def _connection_arg(base: BaseInfo) -> Tuple[str, str]:
    """Возвращает ключ (/F или /S) и адрес базы без кавычек."""
    if base.is_file and base.file_path:
        return "/F", base.file_path
    if not base.is_file and base.server_host and base.server_ref:
        return "/S", f"{base.server_host}\\{base.server_ref}"
    arg = base.launch_arg
    return arg[:2], arg[2:].strip('"')


def build_client_command(
    exe_path: str,
    base: BaseInfo,
    user: str,
    password: str,
    debugger_url: str,
    windows: Optional[bool] = None,
) -> Union[str, List[str]]:
    """Собирает запуск клиента 1С с параметрами отладки.

    Windows: готовая строка. Клиент 1С разбирает командную строку сам и ждёт
    /S"адрес" с обычными кавычками. Если передать subprocess список, кавычки
    внутри аргумента экранируются (/S\\"адрес\\"), и клиент получает адрес
    с лишней обратной чертой — «Ошибка установки соединения».
    Остальные системы: список argv, значения без кавычек.
    """
    if windows is None:
        windows = sys.platform.startswith("win")

    key, value = _connection_arg(base)
    _reject_unsafe("база", value)
    _reject_unsafe("пользователь", user)
    _reject_unsafe("пароль", password)

    tail = ["/DEBUG", "-http", "/DEBUGGERURL", debugger_url, "/DisableStartupMessages"]

    if windows:
        # Обратная черта перед закрывающей кавычкой читалась бы как экранирование.
        if value.endswith("\\") and not value.endswith(":\\"):
            value = value.rstrip("\\")
        parts = [f'"{exe_path}"', "ENTERPRISE", f'{key}"{value}"']
        if user:
            parts.append(f'/N"{user}"')
        if password:
            parts.append(f'/P"{password}"')
        return " ".join(parts + tail)

    args = [exe_path, "ENTERPRISE", f"{key}{value}"]
    if user:
        args.append(f"/N{user}")
    if password:
        args.append(f"/P{password}")
    return args + tail


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Проверяет доступность TCP-порта."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class DebugSession:
    """Сеанс отладки конкретной базы 1С."""

    def __init__(
        self,
        base: BaseInfo,
        platform: Optional[PlatformInfo] = None,
        dbgs_port: int = 1572,
        user: str = "Администратор",
        password: str = "",
        thick_client: bool = False,
        auto_manage_dbgs: bool = True,
        dbgs_host: str = "127.0.0.1",
        alias: Optional[str] = None,
    ):
        self.base = base
        self.platform = platform or detect_platform()

        self.dbgs_host = dbgs_host
        self.dbgs_port = dbgs_port
        self.alias = alias or base.alias
        self.user = user
        self.password = password
        self.thick_client = thick_client
        self.auto_manage_dbgs = auto_manage_dbgs

        self.ui_id = str(uuid.uuid4())
        self.client = RdbgClient(host=self.dbgs_host, port=self.dbgs_port)

        self._dbgs_proc: Optional[subprocess.Popen] = None
        self._app_proc: Optional[subprocess.Popen] = None
        self._is_active = False
        self._ui_registered = False

        # Состояние, которое меняет фоновый цикл событий; доступ только под _lock.
        self._lock = threading.Condition()
        self._targets: Dict[str, Dict[str, str]] = {}
        self._active_target_id: Optional[str] = None
        self._stop_info: Optional[Dict[str, Any]] = None
        self._stop_seq = 0
        self._delivered_seq = 0
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

        self._closing = threading.Event()
        self._pump: Optional[threading.Thread] = None

    # --- Состояние ---

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def active_target_id(self) -> Optional[str]:
        with self._lock:
            return self._active_target_id

    @property
    def targets(self) -> List[Dict[str, str]]:
        """Цели, привязанные к интерфейсу отладчика."""
        with self._lock:
            return [dict(target) for target in self._targets.values()]

    @property
    def current_stop(self) -> Optional[Dict[str, Any]]:
        """Последний останов, пока выполнение не продолжено; иначе None."""
        with self._lock:
            return dict(self._stop_info) if self._stop_info else None

    def add_stop_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Регистрирует функцию, которую фоновый цикл вызывает при каждом останове."""
        with self._lock:
            self._listeners.append(callback)

    # --- Запуск ---

    def _ensure_debugger_server(self) -> None:
        """Проверяет, что сервер отладки отвечает; при необходимости запускает локальный dbgs."""
        if is_port_open(self.dbgs_host, self.dbgs_port):
            return

        can_launch_locally = (
            self.auto_manage_dbgs
            and self.platform is not None
            and bool(self.platform.debugger_server)
            and self.dbgs_host in ("127.0.0.1", "localhost", "::1")
        )
        if not can_launch_locally:
            raise RuntimeError(
                f"Сервер отладки dbgs.exe не отвечает на {self.dbgs_host}:{self.dbgs_port}"
            )

        dbgs_cmd = [
            self.platform.debugger_server,
            "--addr", "127.0.0.1",
            "--port", str(self.dbgs_port),
        ]
        self._dbgs_proc = subprocess.Popen(dbgs_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        if not is_port_open(self.dbgs_host, self.dbgs_port):
            raise RuntimeError(f"Не удалось запустить dbgs.exe на порту {self.dbgs_port}")

    def start(self, initial_breakpoints: Optional[List[Dict[str, Any]]] = None, launch_client: bool = True) -> bool:
        """Запускает сессию отладки.

        launch_client=False — только зарегистрировать интерфейс отладчика
        на указанном сервере отладки, ничего не запуская.
        """
        if launch_client and not self.platform:
            raise RuntimeError("Не найдена установленная платформа 1С:Предприятие 8.3.")

        # 1. Проверяем или запускаем dbgs.exe
        self._ensure_debugger_server()

        # 2. Регистрируем интерфейс отладчика
        status, _ = self.client.attach_debug_ui(self.alias, self.ui_id)
        if status != 200:
            raise RuntimeError(
                f"Сервер отладки {self.dbgs_host}:{self.dbgs_port} не зарегистрировал "
                f"интерфейс отладчика (код {status})."
            )
        self._ui_registered = True

        # 3. Настраиваем типы процессов
        self.client.set_auto_attach_settings(self.alias, self.ui_id)

        # 4. Устанавливаем начальные точки останова (если есть)
        if initial_breakpoints:
            self.set_breakpoints(initial_breakpoints)

        # 5. Запускаем клиент 1С
        if launch_client:
            exe_path = self.platform.thick_client if self.thick_client else self.platform.enterprise
            if not exe_path or not os.path.exists(exe_path):
                raise RuntimeError(f"Исполняемый файл 1С не найден: {exe_path}")
            try:
                cmd = build_client_command(
                    exe_path,
                    self.base,
                    self.user,
                    self.password,
                    f"http://{self.dbgs_host}:{self.dbgs_port}",
                )
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            self._app_proc = subprocess.Popen(cmd)

        # 6. Запускаем цикл событий: он привязывает цели и ловит остановы
        self._is_active = True
        self._pump = threading.Thread(target=self._pump_loop, name="onec-debug-events", daemon=True)
        self._pump.start()
        return True

    # --- Фоновый цикл событий ---

    def _pump_loop(self) -> None:
        last_refresh = 0.0
        while not self._closing.is_set():
            try:
                now = time.monotonic()
                if now - last_refresh >= TARGET_REFRESH_SECONDS:
                    last_refresh = now
                    self._refresh_targets()

                status, text = self.client.ping_ui(self.alias, self.ui_id)
                if self._closing.is_set():
                    break
                if status == 200:
                    events = parse_debug_events(text)
                    if events:
                        self._handle_events(events, text)
                    else:
                        self._closing.wait(0.2)
                elif status == 204:
                    continue  # длинный опрос истёк без событий
                else:
                    # 400 — интерфейс отладчика не зарегистрирован, 0 — сервер недоступен.
                    if status == 400:
                        self.client.attach_debug_ui(self.alias, self.ui_id)
                    self._closing.wait(1.0)
            except Exception:
                logger.exception("Сбой в цикле событий отладки")
                self._closing.wait(1.0)

    def _refresh_targets(self) -> None:
        """Сверяет цели с сервером: привязывает новые, забывает исчезнувшие."""
        try:
            listed = self.client.get_dbg_targets(self.alias, self.ui_id)
        except RdbgUnavailableError:
            return
        listed_ids = {target.get("id") for target in listed}
        with self._lock:
            gone = [target_id for target_id in self._targets if target_id not in listed_ids]
        for target_id in gone:
            self._forget_target(target_id)
        self._attach_targets(listed)

    def _attach_targets(self, targets: List[Dict[str, str]]) -> None:
        """Привязывает к интерфейсу отладчика цели, которых ещё нет в списке.

        Без явной привязки сервер отладки не останавливает цель: проверено
        на dbgs 8.3.27 (настройка автоподключения сама цели не привязывает).
        """
        with self._lock:
            new = [target for target in targets if target.get("id") and target["id"] not in self._targets]
        if not new:
            return
        status, _ = self.client.attach_detach_targets(
            self.alias, self.ui_id, attach=[target["id"] for target in new]
        )
        if status != 200:
            logger.warning("Сервер отладки не привязал цели (код %s)", status)
            return
        with self._lock:
            for target in new:
                self._targets[target["id"]] = dict(target)
            if self._active_target_id is None:
                self._active_target_id = new[0]["id"]
            self._lock.notify_all()

    def _forget_target(self, target_id: str) -> None:
        with self._lock:
            self._targets.pop(target_id, None)
            if self._stop_info and self._stop_info.get("target_id") == target_id:
                self._stop_info = None
            if self._active_target_id == target_id:
                self._active_target_id = next(iter(self._targets), None)
            self._lock.notify_all()

    def _handle_events(self, events: List[Dict[str, Any]], raw: str) -> None:
        for event in events:
            target = event.get("target") or {}
            target_id = target.get("id")
            if event["cmd"] == TARGET_STARTED and target_id:
                self._attach_targets([target])
            elif event["cmd"] == TARGET_QUIT and target_id:
                self._forget_target(target_id)
            elif event["cmd"] == STOP_EVENT:
                self._register_stop(event, raw)

    def _register_stop(self, event: Dict[str, Any], raw: str) -> None:
        target = event.get("target") or {}
        with self._lock:
            self._stop_seq += 1
            stop = {
                "seq": self._stop_seq,
                "target_id": target.get("id"),
                "target_type": target.get("targetType", ""),
                "stop_by_breakpoint": bool(event.get("stop_by_breakpoint")),
                "frames": event.get("frames") or [],
                "raw_stack": raw,
            }
            self._stop_info = stop
            if stop["target_id"]:
                self._active_target_id = stop["target_id"]
            listeners = list(self._listeners)
            self._lock.notify_all()
        for listener in listeners:
            try:
                listener(dict(stop))
            except Exception:
                logger.exception("Сбой в обработчике события останова")

    # --- Ожидание ---

    def wait_for_target(self, timeout_sec: float = 60) -> Optional[str]:
        """Ждёт, пока к интерфейсу отладчика будет привязана хотя бы одна цель.

        Цели привязывает фоновый цикл; сразу после запуска клиента сервер
        отладки может отвечать 400 — это штатно, цикл пережидает такие ответы.
        Возвращает идентификатор активной цели или None по истечении времени.
        """
        deadline = time.monotonic() + max(0.0, timeout_sec)
        with self._lock:
            while not self._targets:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closing.is_set():
                    return None
                self._lock.wait(min(remaining, 0.5))
            return self._active_target_id

    def wait_for_stop(self, timeout_sec: float = 30) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Ждёт останова (точка останова или шаг).

        Возвращает пару (причина, останов):
        - ("stopped", {...}) — останов; один останов выдаётся один раз;
        - ("timeout", None) — время истекло;
        - ("session_stopped", None) — сеанс остановлен во время ожидания.
        Останов, случившийся до вызова и ещё не выданный, возвращается сразу.
        """
        deadline = time.monotonic() + max(0.0, timeout_sec)
        with self._lock:
            while True:
                if self._stop_info and self._stop_info["seq"] > self._delivered_seq:
                    self._delivered_seq = self._stop_info["seq"]
                    return "stopped", dict(self._stop_info)
                if self._closing.is_set() or not self._is_active:
                    return "session_stopped", None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout", None
                self._lock.wait(min(remaining, 0.5))

    # --- Управление выполнением ---

    def set_breakpoints(self, breakpoints: List[Dict[str, Any]]) -> Tuple[int, str]:
        """Устанавливает точки останова (заменяет весь набор)."""
        return self.client.set_breakpoints(self.alias, self.ui_id, breakpoints)

    def _resume(self, action: str) -> Tuple[int, str]:
        """Отправляет команду остановленной цели (или активной, если останова нет)."""
        with self._lock:
            previous = self._stop_info
            target_id = previous["target_id"] if previous else self._active_target_id
            self._stop_info = None
        if not target_id:
            return 0, "Нет активной отладочной цели."
        status, text = self.client.step(self.alias, self.ui_id, target_id, action=action)
        if status != 200 and previous:
            with self._lock:
                if self._stop_info is None:
                    self._stop_info = previous
        return status, text

    def continue_execution(self) -> Tuple[int, str]:
        """Продолжает выполнение остановленной цели."""
        return self._resume("Continue")

    def step_over(self) -> Tuple[int, str]:
        """Шаг через (StepOver)."""
        return self._resume("Step")

    def step_into(self) -> Tuple[int, str]:
        """Шаг с заходом (StepInto)."""
        return self._resume("StepIn")

    def step_out(self) -> Tuple[int, str]:
        """Шаг из (StepOut)."""
        return self._resume("StepOut")

    # --- Завершение ---

    def stop(self):
        """Останавливает сессию: отпускает остановленную цель, отключает интерфейс, завершает процессы."""
        self._is_active = False
        self._closing.set()
        with self._lock:
            stopped_target = self._stop_info.get("target_id") if self._stop_info else None
            self._stop_info = None
            self._lock.notify_all()

        if self._ui_registered:
            self._ui_registered = False
            try:
                if stopped_target:
                    self.client.step(self.alias, self.ui_id, stopped_target, action="Continue")
                self.client.detach_debug_ui(self.alias, self.ui_id)
            except Exception:
                logger.exception("Не удалось отключить интерфейс отладчика")

        if self._app_proc:
            try:
                self._app_proc.terminate()
                self._app_proc.wait(timeout=3)
            except Exception:
                try:
                    self._app_proc.kill()
                except Exception:
                    pass
            self._app_proc = None

        if self._dbgs_proc:
            try:
                self._dbgs_proc.terminate()
                self._dbgs_proc.wait(timeout=2)
            except Exception:
                try:
                    self._dbgs_proc.kill()
                except Exception:
                    pass
            self._dbgs_proc = None

        pump = self._pump
        if pump is not None and pump is not threading.current_thread():
            pump.join(timeout=0.2)
