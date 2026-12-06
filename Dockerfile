# Образ MCP-сервера onec-debug (Streamable HTTP).
# Платформы 1С в образе нет: контейнер не запускает клиент и dbgs, а только
# подключается к уже работающему серверу отладки (launch_client=false).
FROM python:3.12-slim

WORKDIR /app

# Копируем только то, что нужно для установки пакета
COPY pyproject.toml setup.py README.md ./
COPY onec_debug ./onec_debug
RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --no-create-home onec

USER onec

# Порт HTTP MCP сервера
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status == 200 else 1)"]

# Внутри контейнера сервер слушает 0.0.0.0, поэтому нужен токен ONEC_DEBUG_MCP_TOKEN
ENTRYPOINT ["onec-debug"]
CMD ["mcp", "--http", "8080", "--host", "0.0.0.0"]
