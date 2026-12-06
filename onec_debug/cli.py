# -*- coding: utf-8 -*-
"""
Консольный интерфейс (CLI) для onec-debug.
"""

import argparse
import os
import sys

from .detector import detect_platform, list_known_bases, resolve_base, BaseResolveError
from .debug_session import DebugSession, is_port_open
from .http_transport import run_http_mcp_server
from .mcp_server import run_stdio_mcp_server


def cmd_list(args):
    """Выводит список известных баз."""
    bases = list_known_bases()
    if not bases:
        print("Базы 1С не найдены в ibases.v8i.")
        return 0

    print(f"=== Найдено баз 1С: {len(bases)} ===")
    for i, b in enumerate(bases, 1):
        btype = "ФАЙЛОВАЯ" if b.is_file else "СЕРВЕР"
        print(f"[{i:02d}] {b.name}")
        print(f"     Тип:   {btype} (infoBaseAlias: {b.alias})")
        print(f"     Подкл: {b.connect_str}")
        print(f"     Запуск:{b.launch_arg}")
        print()
    return 0


def cmd_run(args):
    """Запускает сессию отладки из консоли."""
    try:
        base_info = resolve_base(args.base)
    except BaseResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    print(f"Запуск отладки для базы: {base_info.name}")
    print(f"  Тип:       {'Файловая' if base_info.is_file else 'Серверная'}")
    print(f"  Alias:     {args.alias or base_info.alias}")
    print(f"  Параметр:  {base_info.launch_arg}")

    session = DebugSession(
        base=base_info,
        user=args.user,
        password=args.password or os.environ.get("ONEC_DEBUG_PASSWORD", ""),
        thick_client=args.thick,
        dbgs_port=args.port,
        dbgs_host=args.dbgs_host,
        alias=args.alias,
        auto_manage_dbgs=not args.no_launch,
    )

    print("Инициализация RDBG и запуск клиента 1С...")
    try:
        session.start(launch_client=not args.no_launch)
    except RuntimeError as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        session.stop()
        return 1

    print("Ожидание подключения отладочной цели (до 60 сек)...")
    target_id = session.wait_for_target(timeout_sec=60)
    if target_id:
        print(f"Цель успешно подключена! Target ID: {target_id}")
    else:
        print("Цель не появилась за время ожидания. Клиент запущен в фоне.")

    print("\nОтладка активна. Нажмите Ctrl+C для остановки и закрытия клиента.")
    try:
        while True:
            reason, stop = session.wait_for_stop(1.0)
            if reason == "session_stopped":
                break
            if reason == "stopped":
                kind = "точка останова" if stop["stop_by_breakpoint"] else "шаг или останов по запросу"
                print(f"[ОСТАНОВ] цель {stop['target_type'] or '?'}: {kind}")
                for frame in stop["frames"]:
                    print(f"  {frame['presentation'] or frame['object_id']} : строка {frame['line']}")
    except KeyboardInterrupt:
        print("\nОстановка сеанса...")
    finally:
        session.stop()
        print("Сеанс отладки завершён.")
    return 0


def cmd_test(args):
    """Проверяет платформу и доступность dbgs."""
    print("=== Проверка окружения 1С ===")
    ok = True
    plat = detect_platform()
    if plat:
        print(f"Платформа 1С: версия {plat.version} в {plat.bin_dir}")
        print(f"  Разрядность: {'64' if plat.is_64bit else '32'} бит")
        print(f"  1cv8c.exe: {plat.enterprise or 'НЕ НАЙДЕН'}")
        print(f"  1cv8.exe:  {plat.thick_client or 'НЕ НАЙДЕН'}")
        print(f"  dbgs.exe:  {plat.debugger_server or 'НЕ НАЙДЕН'}")
        if not plat.enterprise:
            print("  ВНИМАНИЕ: не найден тонкий клиент 1cv8c.exe")
            ok = False
        if not plat.debugger_server:
            print("  ВНИМАНИЕ: не найден dbgs.exe")
            ok = False
    else:
        print("ВНИМАНИЕ: Установленная платформа 1С не обнаружена!")
        ok = False

    bases = list_known_bases()
    print(f"Зарегистрировано баз в ibases.v8i: {len(bases)}")
    for port, purpose in ((1572, "сервер отладки по умолчанию"), (1550, "сервер отладки кластера 1С")):
        port_state = "открыт" if is_port_open("127.0.0.1", port) else "закрыт"
        print(f"Порт {port} на 127.0.0.1: {port_state} ({purpose})")

    if ok:
        print("Всё готово к работе.")
        return 0
    print("Окружение неполное: см. предупреждения выше.")
    return 1


def cmd_mcp(args):
    """Запуск MCP сервера в stdio или HTTP режиме."""
    if args.http:
        return run_http_mcp_server(host=args.host, port=args.http)
    run_stdio_mcp_server()
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Собирает разбор аргументов командной строки."""
    parser = argparse.ArgumentParser(prog="onec-debug", description="onec-debug: Автономная отладка 1С без Конфигуратора")
    subparsers = parser.add_subparsers(dest="subcommand", help="Команды")

    # list
    p_list = subparsers.add_parser("list", help="Список доступных баз 1С")
    p_list.set_defaults(func=cmd_list)

    # run
    p_run = subparsers.add_parser("run", help="Запустить сессию отладки базы")
    p_run.add_argument("base", help="Имя базы, путь к папке или строка подключения")
    p_run.add_argument("-u", "--user", default="Администратор", help="Пользователь 1С (default: Администратор)")
    p_run.add_argument("-p", "--password", default="", help="Пароль пользователя 1С (предпочтительно через ONEC_DEBUG_PASSWORD)")
    p_run.add_argument("--thick", action="store_true", help="Запустить толстый клиент (1cv8.exe)")
    p_run.add_argument("--port", type=int, default=1572, help="Порт dbgs.exe (default: 1572)")
    p_run.add_argument("--dbgs-host", default="127.0.0.1", help="Адрес сервера отладки (default: 127.0.0.1)")
    p_run.add_argument("--no-launch", action="store_true", help="Не запускать dbgs и клиент 1С, только подключиться")
    p_run.add_argument("--alias", default=None, help="Явный infoBaseAlias (по умолчанию вычисляется по базе)")
    p_run.set_defaults(func=cmd_run)

    # test
    p_test = subparsers.add_parser("test", help="Проверка окружения платформы")
    p_test.set_defaults(func=cmd_test)

    # mcp
    p_mcp = subparsers.add_parser("mcp", help="Запуск MCP-сервера для AI-агентов (stdio или HTTP)")
    p_mcp.add_argument("--http", type=int, nargs="?", const=8080, help="Запустить как HTTP-сервер на указанном порту (default: 8080)")
    p_mcp.add_argument("--host", default="127.0.0.1", help="Хост для HTTP-сервера (default: 127.0.0.1)")
    p_mcp.set_defaults(func=cmd_mcp)
    return parser


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if hasattr(args, "func"):
        return args.func(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
