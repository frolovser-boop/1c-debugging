# -*- coding: utf-8 -*-
"""
Управление жизненным циклом сеанса отладки:
- Автозапуск и контроль сервера отладки (dbgs.exe).
- Инициализация и регистрация UI.
- Запуск тонкого / толстого клиента 1С с корректными параметрами отладки.
- Обнаружение и привязка целей.
- Обработка точек останова, шагов и стека вызовов.
- Корректное завершение и освобождение ресурсов.
"""

import os
import socket
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union

from .detector import BaseInfo, PlatformInfo, detect_platform
from .rdbg import RdbgClient, RdbgUnavailableError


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
        self._targets: List[Dict[str, str]] = []
        self._active_target_id: Optional[str] = None
        self._is_active = False

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def active_target_id(self) -> Optional[str]:
        return self._active_target_id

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

        # 2. Регистрируем UI
        self.client.attach_debug_ui(self.alias, self.ui_id)

        # 3. Настраиваем типы процессов
        self.client.set_auto_attach_settings(self.alias, self.ui_id)

        # 4. Устанавливаем начальные точки останова (если есть)
        if initial_breakpoints:
            self.set_breakpoints(initial_breakpoints)

        if not launch_client:
            self._is_active = True
            return True

        # 5. Запускаем клиент 1С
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
        self._is_active = True
        return True

    def wait_for_target(self, timeout_sec: int = 60) -> Optional[str]:
        """Ожидает регистрации отладочной цели в dbgs и привязывает её.

        Сразу после запуска клиента dbgs отвечает 400 «UI не зарегистрирована»,
        пока клиент не установит соединение с отладчиком. Это штатное состояние,
        поэтому такие ответы пережидаются, а не считаются ошибкой.
        """
        t_start = time.time()
        while time.time() - t_start < timeout_sec:
            try:
                # Обновляем регистрацию UI
                self.client.attach_debug_ui(self.alias, self.ui_id)
                targets = self.client.get_dbg_targets(self.alias, self.ui_id)
            except RdbgUnavailableError:
                targets = []

            if targets:
                self._targets = targets
                self._active_target_id = targets[0]["id"]
                # Привязываем цель
                self.client.attach_detach_targets(self.alias, self.ui_id, attach=[self._active_target_id])
                # Запускаем таргет
                self.client.start_target(self._active_target_id)
                return self._active_target_id
            time.sleep(1.0)
        return None

    def set_breakpoints(self, breakpoints: List[Dict[str, Any]]) -> Tuple[int, str]:
        """Устанавливает точки останова."""
        return self.client.set_breakpoints(self.alias, self.ui_id, breakpoints)

    def poll_events(self) -> List[str]:
        """Опрашивает сервер на наличие событий отладки (останов, старт, завершение)."""
        events = []
        if self._active_target_id:
            st_tgt, r_tgt = self.client.ping_target(self._active_target_id)
            if "callStackFormed" in r_tgt:
                events.append("callStackFormed")
            if "targetQuit" in r_tgt:
                events.append("targetQuit")

        st_ui, r_ui = self.client.ping_ui(self.alias, self.ui_id)
        if "callStackFormed" in r_ui:
            events.append("callStackFormed")
        if "targetStarted" in r_ui:
            events.append("targetStarted")

        return events

    def get_stack(self) -> Tuple[int, str]:
        """Возвращает стек вызовов остановленной цели."""
        if not self._active_target_id:
            return 0, "Нет активной отладочной цели."
        return self.client.get_call_stack(self.alias, self.ui_id, self._active_target_id)

    def continue_execution(self) -> Tuple[int, str]:
        """Продолжает выполнение остановленной цели."""
        if not self._active_target_id:
            return 0, "Нет активной отладочной цели."
        return self.client.step(self.alias, self.ui_id, self._active_target_id, action="Continue")

    def step_over(self) -> Tuple[int, str]:
        """Шаг через (StepOver)."""
        if not self._active_target_id:
            return 0, "Нет активной отладочной цели."
        return self.client.step(self.alias, self.ui_id, self._active_target_id, action="Step")

    def step_into(self) -> Tuple[int, str]:
        """Шаг с заходом (StepInto)."""
        if not self._active_target_id:
            return 0, "Нет активной отладочной цели."
        return self.client.step(self.alias, self.ui_id, self._active_target_id, action="StepIn")

    def step_out(self) -> Tuple[int, str]:
        """Шаг из (StepOut)."""
        if not self._active_target_id:
            return 0, "Нет активной отладочной цели."
        return self.client.step(self.alias, self.ui_id, self._active_target_id, action="StepOut")

    def stop(self):
        """Останавливает сессию и завершает процессы."""
        self._is_active = False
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
