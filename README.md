# 1C Debugging (onec-debug)

**Отладка 1С:Предприятия без Конфигуратора для AI-агентов и разработчиков.**

Работает с файловыми и серверными информационными базами, сам находит платформу 1С и базы пользователя, подключается к агентам по протоколу MCP.

---

## Возможности

* **Два режима работы:**
  1. **Автономный (чистый Python, без VS Code):** прямое общение с сервером отладки `dbgs` по протоколу RDBG (HTTP/XML). Не требует графического интерфейса, Node.js и VS Code.
  2. **Через VS Code / Cursor (1C Dev Tools):** работа через расширение из каталога `extension/`.
* **Базы 1С:** имя из списка `ibases.v8i`, каталог файловой базы, строка соединения или форма `хост\имя`.
* **MCP-сервер:** stdio (основной режим) и Streamable HTTP с токеном. Одиннадцать инструментов: запуск, точки останова, ожидание останова, стек, шаги, продолжение, остановка.
* **Автопоиск платформы:** берётся самая новая установленная версия, при равных версиях — 64-разрядная.

---

## Установка

### Из исходников (основной способ)

```bash
git clone https://gitlab.tools.russianpost.ru/1c/common/ai/mcp/1c-debugging.git
# или: git clone https://github.com/frolovser-boop/1c-debugging.git

cd 1c-debugging
pip install -e .
```

Без установки можно запускать `python -m onec_debug ...` из каталога репозитория. В работе используется только стандартная библиотека Python 3.8+.

### Один файл для Windows

```bash
pip install pyinstaller
pyinstaller --onefile --clean --name onec-debug run_entrypoint.py
```

Получается `dist/onec-debug.exe`, которому не нужен установленный Python.

### Один файл для Linux

```bash
python build_linux_app.py
```

Получается `dist/onec-debug-linux` — архив zipapp, который запускается системным `python3`.

Файлы в `dist/` собираются из исходников; после изменения кода их нужно пересобрать.

---

## Консольный интерфейс

### Проверка окружения

```bash
onec-debug test
```

Печатает найденную платформу, её разрядность, наличие `1cv8c`, `1cv8`, `dbgs` и число баз. Код возврата 1, если платформа или её файлы не найдены.

### Список баз

```bash
onec-debug list
```

```text
=== Найдено баз 1С: 2 ===
[01] test
     Тип:   СЕРВЕР (infoBaseAlias: test)
     Подкл: Srvr="localhost";Ref="test";
     Запуск:/S"localhost:1541\test"

[02] test-file
     Тип:   ФАЙЛОВАЯ (infoBaseAlias: DefAlias)
     Подкл: File="C:\1C_Base\test-file";
     Запуск:/F"C:\1C_Base\test-file"
```

### Запуск отладки

```bash
# По имени из списка ibases.v8i (точному или уникальной части имени):
onec-debug run "test"

# С пользователем и портом сервера отладки:
onec-debug run "test" -u "Администратор" --port 1550

# Файловая база по каталогу:
onec-debug run "C:\1C_Base\test-file"

# Серверная база по строке соединения или в форме хост\имя:
onec-debug run 'Srvr="localhost:1541";Ref="test";'
onec-debug run 'localhost\test'

# Только подключиться к работающему серверу отладки, ничего не запуская:
onec-debug run "test" --no-launch --dbgs-host 192.168.1.10 --port 1550
```

Пустое, неоднозначное или неизвестное имя базы — ошибка с кодом 2: инструмент не угадывает базу.

| Параметр | Назначение |
| --- | --- |
| `-u`, `--user` | пользователь 1С, по умолчанию `Администратор` |
| `-p`, `--password` | пароль; предпочтительнее переменная окружения `ONEC_DEBUG_PASSWORD` |
| `--thick` | толстый клиент `1cv8` вместо тонкого |
| `--port` | порт сервера отладки, по умолчанию 1572 |
| `--dbgs-host` | адрес сервера отладки, по умолчанию `127.0.0.1` |
| `--no-launch` | не запускать `dbgs` и клиент, только подключиться |
| `--alias` | явный `infoBaseAlias` |

Пароль передаётся клиенту 1С в командной строке и виден в списке процессов — это ограничение самой платформы.

### Серверные базы и порт сервера отладки

Если сервер 1С запущен с отладкой (`ragent ... -debug -http`), он держит собственный `dbgs`, обычно на порту **1550**. Серверный код регистрируется только там. Поэтому для серверной базы указывайте порт этого сервера отладки (`--port 1550`, в MCP — `dbgs_port`). С портом по умолчанию 1572 инструмент поднимет отдельный `dbgs`, и отлаживаться будет только клиентский код.

---

## Подключение к AI-агентам (MCP)

### stdio — основной режим

**Claude Desktop / Claude Code (`claude_desktop_config.json`):**
```json
{
  "mcpServers": {
    "1c-debug": {
      "command": "python",
      "args": ["-m", "onec_debug", "mcp"],
      "cwd": "C:/путь/к/1c-debugging"
    }
  }
}
```

**Cursor / Cline (после `pip install -e .`):**
```json
{
  "mcpServers": {
    "1c-debug": {
      "command": "onec-debug",
      "args": ["mcp"]
    }
  }
}
```

**Hermes Agent:** скопируйте каталог `skill/1c-debugging` в навыки профиля агента.

### Streamable HTTP — для удалённого агента

Сервер запускается на машине с 1С:

```bash
onec-debug mcp --http 8080
```

* Адрес: `http://127.0.0.1:8080/mcp` (POST — запросы, GET — поток событий SSE, DELETE — завершение сеанса MCP). Проверка живости: `/health`.
* По умолчанию сервер слушает только `127.0.0.1`.
* Токен задаётся переменной `ONEC_DEBUG_MCP_TOKEN`; клиент передаёт его заголовком `Authorization: Bearer <токен>`.
* Запуск на внешнем адресе без токена запрещён: `onec-debug mcp --http 8080 --host 0.0.0.0` завершится с кодом 2, пока токен не задан.
* Запросы из браузера с чужого сайта отклоняются по заголовку `Origin`; дополнительные разрешённые адреса перечисляются через запятую в `ONEC_DEBUG_MCP_ALLOWED_ORIGINS`.

```json
{
  "mcpServers": {
    "1c-debug": {
      "url": "http://127.0.0.1:8080/mcp",
      "headers": { "Authorization": "Bearer <токен>" }
    }
  }
}
```

### Инструменты

| Инструмент | Что делает |
| --- | --- |
| `onec_list_bases` | список баз из `ibases.v8i` |
| `onec_start_debugging` | запускает сеанс: `base`, `user`, `password`, `thick_client`, `dbgs_host`, `dbgs_port`, `launch_client`, `alias` |
| `onec_set_breakpoints` | ставит точки останова; вызов заменяет весь набор, пустой список снимает все |
| `onec_get_targets` | цели отладки (клиент, сервер) |
| `onec_wait_for_stop` | ждёт останова и возвращает цель и стек; истечение времени — не ошибка |
| `onec_get_call_stack` | стек последнего останова |
| `onec_continue` | продолжить выполнение |
| `onec_step_over`, `onec_step_into`, `onec_step_out` | шаги |
| `onec_stop_debugging` | остановить сеанс и закрыть клиент |

Типовой порядок: `onec_start_debugging` → `onec_set_breakpoints` → действие в 1С → `onec_wait_for_stop` → шаг или `onec_continue` → снова `onec_wait_for_stop` → `onec_stop_debugging`.

Особенности:

* В одном процессе сервера один сеанс отладки: новый запуск останавливает предыдущий.
* Точка останова задаётся идентификаторами модуля `object_id` и `property_id` и номером строки. Идентификаторы есть в кадрах стека, которые возвращает `onec_wait_for_stop`.
* Кадры стека идут от верхнего к нижнему; в каждом — `object_id`, `property_id`, `line`, `presentation`.
* Об останове сервер дополнительно сообщает уведомлением `notifications/message` (в stdout и в поток SSE).
* Просмотра переменных и вычисления выражений пока нет.

---

## Режим через VS Code / Cursor (VSIX)

1. Установите расширение:
   ```bash
   code --install-extension extension/whiterabbit.1c-dev-tools-2.10.11.vsix
   ```
2. Откройте проект с файлом `.vscode/launch.json`:
   ```json
   {
     "version": "0.2.0",
     "configurations": [
       {
         "type": "onec",
         "request": "launch",
         "name": "1C: Отладка",
         "debugServerHost": "localhost",
         "debugServerPort": 1572,
         "infoBaseAlias": "test",
         "autoAttachTypes": ["Client", "Server", "Job"]
       }
     ]
   }
   ```
3. Расширение поднимает свой MCP-сервер на порту `18791`. Мост для агентов, которым нужен stdio:
   ```json
   {
     "mcpServers": {
       "1c-debug-vscode": {
         "command": "python",
         "args": ["C:/путь/к/1c-debugging/mcp-bridge/onec_debug_stdio.py"]
       }
     }
   }
   ```

---

## Docker

В образе нет платформы 1С, поэтому контейнер не запускает ни клиент, ни `dbgs`. Он годится только как MCP-сервер, который подключается к уже работающему серверу отладки: в `onec_start_debugging` передают `launch_client: false`, `dbgs_host` и `dbgs_port`. Клиент 1С при этом запускает кто-то другой с параметрами `/DEBUG -http /DEBUGGERURL`.

```bash
docker compose up -d
```

Перед запуском задайте переменную `ONEC_DEBUG_MCP_TOKEN`: без неё контейнер не стартует. Порт публикуется только на `127.0.0.1:8080`. Этот сценарий собран, но на живой базе не проверялся.

---

## Правила работы с протоколом RDBG (проверено на 8.3.27)

1. **infoBaseAlias:** для файловых баз — `DefAlias`, для серверных — имя базы в кластере.
2. **Запуск клиента:** `/DEBUG -http /DEBUGGERURL http://адрес:порт` без суффикса `/e1crdbg`.
3. **Кодировка:** запросы отправляются в UTF-8, сервер отвечает в UTF-8 с BOM.
4. **Привязка целей:** цель нужно явно привязать к интерфейсу отладчика (`attachDetachDbgTargets`), иначе она не останавливается. Инструмент делает это сам по мере появления целей.
5. **Останов:** приходит событием `callStackFormed` в ответе `pingDebugUIParams` вместе со стеком; отдельный запрос стека не нужен.
6. **PropertyID модулей:** модуль управляемого приложения — `d22e852a-cf8a-4f77-8ccb-3548e7792bea`, общий модуль — `d5963243-262e-4398-b4d7-fb16d06484f6`.

---

## Разработка

```bash
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check .
```

Тесты не запускают 1С и не читают настоящий список баз.

---

## Структура проекта

```
1c-debugging/
├── onec_debug/                 # Пакет автономной отладки
│   ├── cli.py                  # Консольный интерфейс (list, run, test, mcp)
│   ├── detector.py             # Поиск платформы 1С и баз, разбор идентификатора базы
│   ├── rdbg.py                 # Клиент протокола RDBG
│   ├── callstack.py            # Разбор событий отладчика и стека вызовов
│   ├── debug_session.py        # Сеанс отладки: процессы, цели, остановы
│   ├── mcp_server.py           # Инструменты MCP, JSON-RPC, режим stdio
│   └── http_transport.py       # Транспорт Streamable HTTP
├── tests/                      # Тесты (pytest) и образцы ответов сервера отладки
├── extension/                  # Расширение 1C Dev Tools (VSIX)
├── mcp-bridge/                 # Stdio-мост к MCP-серверу расширения
├── skill/                      # Навык для агентов Hermes
├── dist/                       # Собранные файлы onec-debug.exe и onec-debug-linux
├── build_linux_app.py          # Сборка onec-debug-linux
├── run_entrypoint.py           # Точка входа для сборки onec-debug.exe
├── Dockerfile, docker-compose.yml
├── pyproject.toml              # Описание пакета, настройки pytest и ruff
└── README.md
```

---

## Лицензия

MIT License. См. [LICENSE](LICENSE).
Расширение 1C Dev Tools (каталог `extension/`) распространяется по лицензии MIT (© Andrew Ponomarev).
