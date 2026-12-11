FROM python:3.12-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-editable --link-mode=copy

FROM golang:1.27.4-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS whatsapp-client

WORKDIR /build
COPY src/aelev_media_engine/adapters/whatsapp/client/go.mod src/aelev_media_engine/adapters/whatsapp/client/go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY src/aelev_media_engine/adapters/whatsapp/client/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=1 go build -trimpath -ldflags="-s -w" -o /out/media-engine-whatsapp . \
    && CGO_ENABLED=1 sh ./collect-licenses.sh /out/licenses

FROM postgres:18.7-bookworm@sha256:e742a2668255221388004f3a42b6150a2103f5054ab3a4a93ae9e4f01e551c35 AS postgres-client

FROM python:3.12-slim-bookworm AS runtime-with-postgres

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AELEV_MEDIA_SETUP_DIR=/var/lib/media-engine
WORKDIR /app
RUN useradd --uid 10001 --create-home media-engine \
    && install -d -m 0700 -o media-engine -g media-engine /var/lib/media-engine
COPY --from=postgres-client \
    /usr/lib/postgresql/18/bin/pg_dump \
    /usr/lib/postgresql/18/bin/pg_restore \
    /usr/lib/postgresql/18/bin/psql \
    /usr/local/bin/
COPY --from=postgres-client \
    /usr/lib/*/libpq.so.5.* \
    /usr/lib/*/libldap-2.5.so.0.* \
    /usr/lib/*/liblber-2.5.so.0.* \
    /usr/lib/*/libsasl2.so.2.* \
    /usr/local/lib/
COPY --from=postgres-client /usr/share/doc/libpq5/copyright /usr/share/doc/libpq5/copyright
COPY --from=postgres-client /usr/share/doc/postgresql-client-18/copyright /usr/share/doc/postgresql-client-18/copyright
COPY --from=postgres-client /usr/share/doc/libldap-2.5-0/copyright /usr/share/doc/libldap-2.5-0/copyright
COPY --from=postgres-client /usr/share/doc/libsasl2-2/copyright /usr/share/doc/libsasl2-2/copyright
RUN ldconfig \
    && pg_dump --version \
    && pg_restore --version \
    && psql --version

FROM runtime-with-postgres

COPY --from=builder /app/.venv ./.venv
COPY --from=whatsapp-client /out/media-engine-whatsapp /usr/local/bin/media-engine-whatsapp
COPY --from=whatsapp-client /out/licenses /usr/share/doc/media-engine-whatsapp
COPY alembic.ini ./
COPY migrations ./migrations
COPY tools/backup.py tools/backup_common.py tools/restore.py ./tools/
COPY deploy/cloudflare/worker.mjs ./deploy/cloudflare/worker.mjs

USER media-engine
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn aelev_media_engine.site:create_site --factory --host 0.0.0.0 --port \"${PORT:-8000}\""]
