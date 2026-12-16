import asyncio
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND, enqueue_daily_backup
from aelev_media_engine.security.access import Principal, principal_for_actor
from aelev_media_engine.security.models import Actor
from aelev_media_engine.setup_db import _migrate
from aelev_media_engine.source_adapters.contracts import Fetch, SourceBatch, SourceUnavailable
from aelev_media_engine.source_adapters.telegram import sources as telegram_sources
from aelev_media_engine.sources.models import Source, SourceRevision


def github_repository_html(
    repository_id: int,
    owner: str,
    name: str,
    branch: str,
    sha: str,
    *,
    explicit_branch: bool = False,
    public: bool = True,
) -> bytes:
    data = {
        "payload": {
            "codeViewLayoutRoute": {
                "repo": {
                    "id": repository_id,
                    "ownerLogin": owner,
                    "name": name,
                    "defaultBranch": branch,
                    "public": public,
                    "private": not public,
                },
                "refInfo": {
                    "name": f"refs/heads/{branch}" if explicit_branch else branch,
                    "currentOid": sha,
                },
            },
        },
    }
    return (
        '<script type="application/json" data-target="react-app.embeddedData">'
        + json.dumps(data)
        + "</script>"
    ).encode()


@pytest.fixture(autouse=True)
def isolated_material_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(_url: str) -> None:
        return None

    monkeypatch.setattr(material_probe, "fetch_material_page", unavailable)
    monkeypatch.setattr(material_probe, "fetch_linked_article_page", unavailable)


@pytest.fixture
def unavailable_telegram_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(
        _fetch: Fetch, _username: str, *, cursor: str | None = None, include_content: bool = False
    ) -> SourceBatch:
        raise SourceUnavailable("Публичный предпросмотр недоступен")

    monkeypatch.setattr(telegram_sources, "read_telegram_preview", unavailable)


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
async def migrated_schema(postgres_schema: Settings) -> Settings:
    await asyncio.to_thread(
        _migrate, postgres_schema.database_url, Path(__file__).resolve().parents[1]
    )
    # The release fixtures exercise a newsroom configured for the three legacy languages.
    engine = create_engine(postgres_schema)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE editorial_language_settings SET languages = '{ru,sr-Latn,en}'")
            )
    finally:
        await engine.dispose()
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


async def finish_daily_backup(settings: Settings, day: datetime | None = None) -> None:
    """Подготовить редакцию, которая уже сделала резервную копию за сегодня."""
    engine = create_engine(settings)
    now = day or utc_now()
    try:
        async with create_sessions(engine).begin() as session:
            await enqueue_daily_backup(session, now)
            await session.execute(
                update(Job)
                .where(Job.kind == BACKUP_JOB_KIND, Job.idempotency_key == now.date().isoformat())
                .values(state=JobState.SUCCEEDED, attempts=1)
            )
    finally:
        await engine.dispose()


@pytest.fixture
async def daily_backup_done(migrated_schema: Settings) -> None:
    await finish_daily_backup(migrated_schema)


async def editor_principal(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> Principal:
    actor_id = UUID((await client.get("/api/v1/auth/session")).json()["actor"]["actor_id"])
    async with sessions() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        return await principal_for_actor(session, actor)


async def accept_screened_candidate(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    revision_id: UUID,
    policy_version: int,
) -> None:
    """Воспроизвести согласование до перехода на автоматическую подготовку."""
    editor = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        revision = await session.get_one(SourceRevision, revision_id)
        source = await session.get_one(Source, revision.source_id)
        if revision.published_at and revision.published_at < source.created_at:
            source.created_at = revision.published_at
        session.add(
            EditorialSelection(
                revision_id=revision_id,
                policy_version=policy_version,
                topic="Исследование рынка",
                reason="Содержит материал для исследования.",
                created_at=utc_now(),
            )
        )
        await session.flush()
        session.add(
            EditorialCandidateDecision(
                revision_id=revision_id,
                policy_version=policy_version,
                editor_id=editor.actor_id,
                decision="accepted",
                decided_at=utc_now(),
            )
        )
