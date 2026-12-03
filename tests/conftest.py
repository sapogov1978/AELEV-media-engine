import os
import subprocess
import sys
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from aelev_media_engine import source_sync
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.security.access import Principal, principal_for_actor
from aelev_media_engine.security.models import Actor
from aelev_media_engine.source_adapters.contracts import Fetch, SourceBatch, SourceUnavailable


@pytest.fixture
def unavailable_telegram_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(
        _fetch: Fetch, _username: str, *, cursor: str | None = None
    ) -> SourceBatch:
        raise SourceUnavailable("Публичный предпросмотр недоступен")

    monkeypatch.setattr(source_sync, "read_telegram_preview", unavailable)


def run_cli(settings: Settings, *args: str) -> str:
    environment = {
        **os.environ,
        "AELEV_MEDIA_DATABASE_URL": settings.database_url.get_secret_value(),
    }
    result = subprocess.run(
        [sys.executable, "-m", *args],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.fixture
async def postgres_schema() -> AsyncIterator[Settings]:
    database_url = os.environ.get("AELEV_MEDIA_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Задайте AELEV_MEDIA_TEST_DATABASE_URL для изолированной базы PostgreSQL")

    configured = Settings(database_url=SecretStr(database_url))
    engine = create_engine(configured)
    schema = f"dev01_{uuid4().hex}"
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))

        scoped_url = configured.sqlalchemy_url().update_query_dict(
            {"options": f"-csearch_path={schema}"}
        )
        try:
            yield Settings(database_url=SecretStr(scoped_url.render_as_string(hide_password=False)))
        finally:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()


@pytest.fixture
def migrated_schema(postgres_schema: Settings) -> Settings:
    run_cli(postgres_schema, "alembic", "upgrade", "head")
    return postgres_schema


@pytest.fixture
async def database_sessions(
    migrated_schema: Settings,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated_schema)
    try:
        yield create_sessions(engine)
    finally:
        await engine.dispose()


async def editor_principal(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> Principal:
    actor_id = UUID((await client.get("/api/v1/auth/session")).json()["actor"]["actor_id"])
    async with sessions() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        return await principal_for_actor(session, actor)
