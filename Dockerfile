FROM python:3.12-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --uid 10001 --create-home media-engine
COPY --from=builder /app/.venv ./.venv
COPY alembic.ini ./
COPY migrations ./migrations

USER media-engine
EXPOSE 8000
CMD ["uvicorn", "aelev_media_engine.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
