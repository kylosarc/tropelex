FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TROPELEX_HOST=0.0.0.0 \
    TROPELEX_PORT=8766

WORKDIR /app

COPY requirements.txt pyproject.toml README.md ./
COPY core ./core
COPY adapters ./adapters
COPY scripts ./scripts

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -e .

# Runtime assets and supporting project files.
COPY UI ./UI
COPY site ./site
COPY docs ./docs
COPY templates ./templates
COPY images ./images
COPY tests ./tests
COPY plugins ./plugins
COPY mcp_server ./mcp_server
COPY .opencode ./.opencode

EXPOSE 8766

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/api/health', timeout=3)"

CMD ["python", "-m", "core.tropebook.web.server"]
