# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

RUN groupadd --system clearflow && useradd --system --gid clearflow --create-home clearflow

WORKDIR /app
COPY --from=builder --chown=clearflow:clearflow /app/.venv /app/.venv
COPY --chown=clearflow:clearflow alembic.ini ./
COPY --chown=clearflow:clearflow alembic ./alembic
COPY --chown=clearflow:clearflow samples ./samples

USER clearflow
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn clearflow.main:app --host 0.0.0.0 --port 8000"]
