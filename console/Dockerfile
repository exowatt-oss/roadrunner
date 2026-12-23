# Roadrunner console: the React SPA built with Node, served by the FastAPI backend.
# Build from this directory:  <runtime> build -t roadrunner-console:local .
# The same image runs the outage watcher (python -m app.watcher tick) and the analytics
# collector (python -m app.analytics collect) as one-shot jobs.

# ---- frontend -------------------------------------------------------------------------
FROM node:22-slim AS frontend
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- backend --------------------------------------------------------------------------
FROM python:3.13-slim AS runtime
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_DEFAULT_INDEX=https://pypi.org/simple

WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/src ./src
COPY backend/scripts ./scripts
RUN uv sync --frozen --no-dev

COPY --from=frontend /src/frontend/dist /app/static

RUN useradd --system --uid 10001 --home-dir /app roadrunner \
    && chown -R roadrunner /app
USER roadrunner

ENV PATH=/app/.venv/bin:$PATH \
    STATIC_DIR=/app/static \
    APP_ENV=prod \
    ENVIRONMENT=production

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
