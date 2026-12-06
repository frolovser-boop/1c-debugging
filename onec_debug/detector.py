# -*- coding: utf-8 -*-
"""
Автообнаружение окружения 1С (Кроссплатформенное: Windows и Linux):
- Поиск установленных платформ 1С (8.3.x).
- Парсинг зарегистрированных баз из ibases.v8i.
- Нормализация параметров подключения (файловые vs серверные базы, расчет infoBaseAlias).
"""

import os
import re
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class PlatformInfo:
    version: str
    bin_dir: str
    enterprise: Optional[str]
    thick_client: Optional[str]
    debugger_server: Optional[str]


@dataclass
class BaseInfo:
    name: str
    connect_str: str
    is_file: bool
    alias: str
    launch_arg: str  # например, /F"..." или /S"..."
    file_path: Optional[str] = None
    server_host: Optional[str] = None
    server_ref: Optional[str] = None


class BaseResolveError(ValueError):
    """Не удалось однозначно определить базу по идентификатору."""


def detect_platform(preferred_version: Optional[str] = None) -> Optional[PlatformInfo]:
    """Находит установленные версии платформы 1С и возвращает пути к исполняемым файлам (Windows и Linux)."""
    is_windows = sys.platform.startswith("win")

    if is_windows:
        search_dirs = [
            r"C:\Program Files\1cv8",
            r"C:\Program Files (x86)\1cv8"
        ]
        exe_ext = ".exe"
    else:
        search_dirs = [
            "/opt/1cv8/x86_64",
            "/opt/1cv8/i386",
            "/opt/1C/v8.3/x86_64",
            "/opt/1C/v8.3/i386",
            "/opt/1cv8/common"
        ]
        exe_ext = ""

    found_versions = []
    version_regex = re.compile(r"^8\.3\.\d+\.\d+$")

    for base_dir in search_dirs:
        if not os.path.exists(base_dir):
            continue
        try:
            for entry in os.listdir(base_dir):
                full_path = os.path.join(base_dir, entry)
                # На Windows bin_path = <ver>/bin, на Linux часто сразу в папке версии или в bin
                if os.path.isdir(os.path.join(full_path, "bin")):
                    bin_path = os.path.join(full_path, "bin")
                elif os.path.isdir(full_path) and version_regex.match(entry):
                    bin_path = full_path
                else:
                    continue

                if version_regex.match(entry):
                    ver_tuple = tuple(int(x) for x in entry.split("."))
                    found_versions.append((ver_tuple, entry, bin_path))
        except Exception:
            continue

    if not found_versions:
        # Поиск по PATH не реализован.
        return None

    # Сортируем версии по возрастанию
    found_versions.sort(key=lambda x: x[0])

    chosen_bin = None
    chosen_ver = None

    if preferred_version:
        for _ver_tup, ver_str, bpath in found_versions:
            if ver_str == preferred_version or ver_str.startswith(preferred_version):
                chosen_bin = bpath
                chosen_ver = ver_str
                break

    if not chosen_bin:
        chosen_ver = found_versions[-1][1]
        chosen_bin = found_versions[-1][2]

    c_exe = os.path.join(chosen_bin, f"1cv8c{exe_ext}")
    t_exe = os.path.join(chosen_bin, f"1cv8{exe_ext}")
    d_exe = os.path.join(chosen_bin, f"dbgs{exe_ext}")

    return PlatformInfo(
        version=chosen_ver,
        bin_dir=chosen_bin,
        enterprise=c_exe if os.path.exists(c_exe) else None,
        thick_client=t_exe if os.path.exists(t_exe) else None,
        debugger_server=d_exe if os.path.exists(d_exe) else None
    )


def list_known_bases() -> List[BaseInfo]:
    """Считывает все зарегистрированные базы пользователя из ibases.v8i (Windows и Linux)."""
    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA", "")
    local_appdata = os.environ.get("LOCALAPPDATA", "")

    paths_to_try = [
        # Windows
        os.path.join(appdata, "1C", "1CEStart", "ibases.v8i"),
        os.path.join(local_appdata, "1C", "1CEStart", "ibases.v8i"),
        # Linux
        os.path.join(home, ".1C", "1CEStart", "ibases.v8i"),
        os.path.join(home, ".1C", "1client", "ibases.v8i"),
        os.path.join(home, ".1cv8", "1C", "1c", "ibases.v8i"),
        os.path.join(home, ".1cv8", "1cv8.v8i"),
    ]

    file_path = None
    for p in paths_to_try:
        if p and os.path.exists(p):
            file_path = p
            break

    if not file_path:
        return []

    try:
        with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
            content = f.read()
    except Exception:
        return []

    bases = []
    current_name = None
    current_params: Dict[str, str] = {}

    for line in content.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            if current_name and "Connect" in current_params:
                info = _parse_connect_string(current_name, current_params["Connect"])
                if info:
                    bases.append(info)
            current_name = line[1:-1]
            current_params = {}
        elif current_name and "=" in line:
            k, v = line.split("=", 1)
            current_params[k.strip()] = v.strip()

    if current_name and "Connect" in current_params:
        info = _parse_connect_string(current_name, current_params["Connect"])
        if info:
            bases.append(info)

    return bases


# --- Сборка параметров базы ---

_INVALID_CHARS_RE = re.compile(r'["\x00-\x1f\x7f]')
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SERVER_ID_RE = re.compile(r"^(?P<host>[A-Za-z0-9._-]+)(?::(?P<port>\d{1,5}))?\\(?P<ref>[^\\/:*?\"<>|]+)$")


def _check_value(label: str, value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise BaseResolveError(f"Пустое значение {label} в параметрах подключения.")
    if _INVALID_CHARS_RE.search(cleaned):
        raise BaseResolveError(f"Недопустимые символы в значении {label}.")
    return cleaned


def _file_base(name: str, path: str, connect_str: Optional[str] = None) -> BaseInfo:
    path = _check_value("пути к базе", path)
    return BaseInfo(
        name=name or path,
        connect_str=connect_str or f'File="{path}";',
        is_file=True,
        alias="DefAlias",
        launch_arg=f'/F"{path}"',
        file_path=path,
    )


def _server_base(name: str, host: str, ref: str, connect_str: Optional[str] = None) -> BaseInfo:
    host = _check_value("адреса сервера", host)
    ref = _check_value("имени базы", ref)
    cluster_str = host if ":" in host else f"{host}:1541"
    return BaseInfo(
        name=name or ref,
        connect_str=connect_str or f'Srvr="{cluster_str}";Ref="{ref}";',
        is_file=False,
        alias=ref,
        launch_arg=f'/S"{cluster_str}\\{ref}"',
        server_host=cluster_str,
        server_ref=ref,
    )


def _parse_connect_string(name: str, connect_str: str) -> Optional[BaseInfo]:
    """Парсит строку соединения 1С (File=... или Srvr=...;Ref=...;).

    Записи с недопустимыми значениями пропускаются: одна испорченная строка
    в ibases.v8i не должна ломать весь список баз.
    """
    clean_conn = connect_str.strip().rstrip(";")

    m_file = re.search(r'File="?([^";]+)"?', clean_conn, re.IGNORECASE)
    if m_file:
        try:
            return _file_base(name, m_file.group(1), connect_str)
        except BaseResolveError:
            return None

    m_srvr = re.search(r'Srvr="?([^";]+)"?', clean_conn, re.IGNORECASE)
    m_ref = re.search(r'Ref="?([^";]+)"?', clean_conn, re.IGNORECASE)
    if m_srvr and m_ref:
        try:
            return _server_base(name, m_srvr.group(1), m_ref.group(1), connect_str)
        except BaseResolveError:
            return None

    return None


def _looks_like_path(identifier: str) -> bool:
    if _DRIVE_PATH_RE.match(identifier):
        return True
    if identifier.startswith(("\\\\", "/", ".", "~")):
        return True
    return "/" in identifier


def resolve_base(identifier: str) -> BaseInfo:
    """
    Разрешает базу по идентификатору в таком порядке:

    1. точное имя из ibases.v8i (без учёта регистра);
    2. существующий каталог — файловая база;
    3. строка соединения File=...;
    4. строка соединения Srvr=...;Ref=...;;
    5. форма хост[:порт]\\имя;
    6. уникальная часть имени из ibases.v8i.

    Неизвестный, неоднозначный или пустой идентификатор, а также несуществующий
    путь дают BaseResolveError. Запасного варианта «любая строка — база на
    localhost» нет.

    Известное ограничение: несуществующий относительный путь вида Bases\\demo
    неотличим от формы хост\\имя и будет принят как серверная база.
    """
    if not isinstance(identifier, str):
        raise BaseResolveError("Идентификатор базы должен быть строкой.")

    candidate = identifier.strip()
    if not candidate:
        raise BaseResolveError(
            "Идентификатор базы не задан. Укажите имя базы, путь к каталогу или строку соединения."
        )
    if re.search(r"[\x00-\x1f\x7f]", identifier):
        raise BaseResolveError("Идентификатор базы содержит недопустимые управляющие символы.")
    if candidate.count('"') % 2:
        raise BaseResolveError("Некорректная строка соединения: непарная двойная кавычка.")

    known = list_known_bases()
    lowered = candidate.lower()

    for base in known:
        if base.name.lower() == lowered:
            return base

    if os.path.isdir(candidate):
        abs_path = os.path.abspath(candidate)
        name = os.path.basename(abs_path.rstrip("\\/")) or abs_path
        return _file_base(name, abs_path)

    match_file = re.search(r'File="?([^";]+)"?', candidate, re.IGNORECASE)
    if match_file:
        path = match_file.group(1).strip()
        name = os.path.basename(path.rstrip("\\/")) or path
        return _file_base(name, path, candidate)

    match_srvr = re.search(r'Srvr="?([^";]+)"?', candidate, re.IGNORECASE)
    match_ref = re.search(r'Ref="?([^";]+)"?', candidate, re.IGNORECASE)
    if match_srvr and match_ref:
        ref = match_ref.group(1).strip()
        return _server_base(ref, match_srvr.group(1), ref, candidate)

    if _looks_like_path(candidate):
        raise BaseResolveError(f"Каталог базы не найден: {candidate}. Проверьте путь.")

    match_id = _SERVER_ID_RE.match(candidate)
    if match_id:
        ref = match_id.group("ref")
        host = match_id.group("host")
        port = match_id.group("port")
        server = f"{host}:{port}" if port else host
        return _server_base(ref, server, ref)

    matches = [base for base in known if lowered in base.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        names = ", ".join(base.name for base in matches[:10])
        raise BaseResolveError(
            f"Неоднозначное имя базы '{candidate}'. Подходят: {names}. Укажите точное имя."
        )

    raise BaseResolveError(
        f"База не найдена: '{candidate}'. Посмотрите список командой 'onec-debug list' "
        "или укажите строку соединения."
    )
