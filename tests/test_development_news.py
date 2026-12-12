from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import editor_principal
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    DevelopmentNewsRequest,
    DevelopmentNewsResult,
)
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.source_adapters.contracts import SourceBatch
from aelev_media_engine.source_adapters.github.source import _changelog_records
from aelev_media_engine.source_sync import _import_read, _snapshot
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    current_development_revisions,
    import_source_batch,
    register_source,
    revoke_source_access,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

_PROPOSALS = "/api/v1/content/development-proposals"
_TECHNICAL = "Версия 0.2.2. Сборки AMD64 и ARM64. Исправлена запятая."
_EFFECT = "Публикация восстанавливается с последней подтверждённой отправки после перезапуска."
_NEWS_TEXT = "Media Engine теперь восстанавливает очередь после перезапуска."
_IMPACT = "Редакция продолжает выпуск с сохранённого результата вместо повторной отправки."
_ANALYSIS = frozenset({SourceOperation.MODEL, SourceOperation.STORE})


class _Provider:
    def __init__(self) -> None:
        self.calls: list[DevelopmentNewsRequest] = []
        self.before_admission: Callable[[], Awaitable[None]] | None = None
        self.before_reply: Callable[[], Awaitable[None]] | None = None
        self.quote = _EFFECT
        self.text = _NEWS_TEXT

    async def propose_development_news(
        self, request: DevelopmentNewsRequest, admit: ModelAdmission
    ) -> DevelopmentNewsResult | None:
        if self.before_admission is not None:
            await self.before_admission()
        if not await admit():
            return None
        self.calls.append(request)
        if self.before_reply is not None:
            await self.before_reply()
        if request.text == _TECHNICAL:
            return DevelopmentNewsResult(
                language=request.language,
                assessment="technical_only",
                title=None,
                text=None,
                reader_impact=None,
                evidence_excerpt=None,
            )
        return DevelopmentNewsResult(
            language=request.language,
            assessment="significant",
            title="Выпуск выдерживает перезапуск",
            text=self.text,
            reader_impact=_IMPACT,
            evidence_excerpt=self.quote,
        )


@pytest.fixture
async def editorial(
    migrated_schema: Settings,
) -> AsyncIterator[tuple[AsyncClient, _Provider]]:
    provider = _Provider()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        development_news_provider=provider,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client, provider


async def _source(
    session: AsyncSession, editor: Principal, index: int, *, model_allowed: bool = True
) -> Source:
    source = await register_source(
        session,
        SourceDraft(
            kind=SourceKind.DEVELOPMENT,
            adapter="github",
            url=f"https://github.com/aelev/repo-{index}/blob/main/CHANGELOG.md",
            display_name=f"AELEV Repo {index}",
            external_id=str(index + 100),
        ),
        principal=editor,
    )
    await update_source(
        session,
        source.id,
        SourceUpdate(
            access=SourceAccess.PUBLIC,
            permissions=_ANALYSIS if model_allowed else frozenset({SourceOperation.STORE}),
        ),
        editor,
    )
    return await set_source_enabled(session, source.id, True, editor, kind=SourceKind.DEVELOPMENT)


def _event(source: Source, body: str, *, days_ago: int, name: str) -> SourceImportEvent:
    return SourceImportEvent(
        external_id=name,
        revision="revision",
        url=source.url.replace("/main/", f"/{'a' * 40}/") + "#L5-L8",
        published_at=utc_now() - timedelta(days=days_ago),
        text=body,
    )


async def _tick(client: AsyncClient) -> None:
    headers = _tick_headers(str(uuid4()), drift=int((utc_now() - NOW).total_seconds()))
    reply = await client.post("/internal/tick", headers=headers)
    assert reply.status_code == 200, reply.text


@pytest.mark.postgres
async def test_signed_tick_filters_ready_repositories_while_other_histories_are_imported(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        sources = [
            await _source(session, editor, index, model_allowed=index != 2) for index in range(4)
        ]
        old = _event(sources[0], _TECHNICAL, days_ago=40, name="builds")
        new = _event(sources[1], _EFFECT, days_ago=30, name="recovery")
        denied = _event(sources[2], "Текст без допуска модели.", days_ago=50, name="no-model")
        partial = _event(sources[3], _EFFECT, days_ago=60, name="partial-history")
        for source, event in zip(sources, (old, new, denied, partial), strict=True):
            await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(event,),
                    next_cursor="initial",
                    advance_cursor=True,
                ),
            )
    await _tick(client)
    assert provider.calls == []
    assert (await client.get(_PROPOSALS)).json() == []

    async with database_sessions.begin() as session:
        for source in sources[:3]:
            await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(),
                    expected_cursor="initial",
                    next_cursor="done",
                    advance_cursor=True,
                    initial_complete=True,
                ),
            )
    await _tick(client)
    results = (await client.get(_PROPOSALS)).json()
    assert [(item["status"], item["draft_id"]) for item in results] == [("technical_only", None)]
    assert results[0]["source_url"] == old.url
    await _tick(client)
    await _tick(client)
    results = (await client.get(_PROPOSALS)).json()
    assert [item["status"] for item in results] == ["technical_only", "draft_created"]
    assert [request.url for request in provider.calls] == [old.url, new.url]
    created = results[1]
    assert created["automatic"] and created["language"] == "ru"
    draft = await client.get(f"/api/v1/content/{created['draft_id']}")
    assert draft.json()["source_url"] == new.url and draft.json()["reader_impact"] == _IMPACT
    assert draft.status_code == 200
    assert draft.json()["revisions"][0]["title"] == "Выпуск выдерживает перезапуск"
    assert draft.json()["revisions"][0]["text"].count(_IMPACT) == 1
    assert all(request.prompt_version == "v3" for request in provider.calls)
    review = await client.get(f"/api/v1/content/{created['draft_id']}/review")
    assert not review.json()["original_decision"]
    async with database_sessions() as session:
        stored_sources = await session.scalars(
            select(SourceRevision.url).where(SourceRevision.url.in_((old.url, denied.url)))
        )
        assert set(stored_sources) == {old.url, denied.url}
        [stored] = list(await session.scalars(select(Draft)))
        assert stored.owner_id == editor.actor_id


@pytest.mark.postgres
async def test_reread_after_grant_creates_draft_once_and_preserves_old_observation(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        await update_source(session, source.id, SourceUpdate(permissions=frozenset()), editor)
        event = _event(source, _EFFECT, days_ago=1, name="recovery")
        original_read = SourceImportBatch(
            source_id=source.id,
            records=(event,),
            advance_cursor=True,
            next_cursor="same-github-commit",
            initial_complete=True,
        )
        imported = await import_source_batch(session, original_read)
        historical_id = imported.records[0].revision_id
        await update_source(session, source.id, SourceUpdate(permissions=_ANALYSIS), editor)
        assert source.cursor is None
        assert source.last_read_at is None
        replay = await import_source_batch(session, original_read)
        revision_id = replay.records[0].revision_id
        assert replay.records[0].created and revision_id != historical_id
        assert (await session.get_one(SourceRevision, historical_id)).text is None
        assert (await session.get_one(SourceRevision, revision_id)).text == _EFFECT
        duplicate = await import_source_batch(session, original_read)
        assert not duplicate.records[0].created and duplicate.records[0].revision_id == revision_id

    legacy = await client.post(
        _PROPOSALS, headers=csrf(client), json={"source_revision_id": str(historical_id)}
    )
    assert legacy.status_code == 409
    await _tick(client)
    await _tick(client)
    assert len(provider.calls) == 1
    [draft] = (await client.get("/api/v1/content", params={"source_group": "internal"})).json()
    assert draft["source_revision_id"] == str(revision_id)


@pytest.mark.postgres
@pytest.mark.parametrize("before_send", [True, False])
async def test_manual_news_rejects_unobserved_model_permission_and_revoked_policy(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    before_send: bool,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        unavailable = await _source(session, editor, 1, model_allowed=False)
        available = await _source(session, editor, 2)
        records = []
        for source in (unavailable, available):
            imported = await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(_event(source, _EFFECT, days_ago=1, name="recovery"),),
                ),
            )
            records.append({"source_revision_id": str(imported.records[0].revision_id)})
        await update_source(session, unavailable.id, SourceUpdate(permissions=_ANALYSIS), editor)
    await _tick(client)
    denied = await client.post(_PROPOSALS, headers=csrf(client), json=records[0])
    assert denied.status_code == 403

    accepted = await client.post(_PROPOSALS, headers=csrf(client), json=records[1])
    assert accepted.status_code == 202, accepted.text
    replay = await client.post(_PROPOSALS, headers=csrf(client), json=records[1])
    assert replay.json() == accepted.json()
    assert accepted.headers["Location"] == accepted.json()["url"]
    assert provider.calls == []

    async def revoke() -> None:
        async with database_sessions.begin() as session:
            await revoke_source_access(session, available.id)

    if before_send:
        provider.before_admission = revoke
    else:
        provider.before_reply = revoke
    await _tick(client)
    outcome = (await client.get(accepted.headers["Location"])).json()
    assert outcome["status"] == "unavailable" and outcome["draft_id"] is None
    assert len(provider.calls) == (0 if before_send else 1)
    assert (await client.get("/api/v1/content")).json() == []


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("quote", "text"),
    [
        pytest.param("Такого утверждения нет в ченджлоге.", _NEWS_TEXT, id="unknown-quote"),
        pytest.param(None, "Очередь восстановлена; выпуск можно продолжить.", id="semicolon"),
        pytest.param(
            None,
            "Теперь после любого перезапуска приложение снова может самостоятельно продолжать "
            "выпуск из очереди с последней успешной отправки без повторного размещения "
            "ранее опубликованного поста.",
            id="long-sentence",
        ),
    ],
)
async def test_news_retries_invalid_model_output_without_creating_a_duplicate(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    quote: str | None,
    text: str,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    changelog = "Очередь запоминает последнюю успешную отправку; выпуск продолжится с этого места."
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, changelog, days_ago=1, name="recovery"),),
            ),
        )
    await _tick(client)
    response = await client.post(
        _PROPOSALS,
        headers=csrf(client),
        json={"source_revision_id": str(imported.records[0].revision_id)},
    )
    assert response.status_code == 202
    provider.quote = quote if quote is not None else changelog
    provider.text = text
    handler = build_job_handlers(None, development_news_provider=provider)[DEVELOPMENT_NEWS_KIND]
    handlers = {DEVELOPMENT_NEWS_KIND: handler}
    rejected = await run_batch(database_sessions, handlers, max_jobs=1)
    assert rejected.failed == 1
    assert (await client.get("/api/v1/content")).json() == []
    async with database_sessions() as session:
        [job] = list(await session.scalars(select(Job).where(Job.kind == DEVELOPMENT_NEWS_KIND)))
        assert job.state == JobState.QUEUED and job.attempts == 1
        due_at = job.available_at
    provider.quote = changelog
    provider.text = _NEWS_TEXT
    recovered = await run_batch(
        database_sessions,
        handlers,
        clock=lambda: due_at,
    )
    assert recovered.succeeded == 1
    assert len(provider.calls) == 2 and provider.calls[1].language == Language.RU
    assert (await client.get(response.headers["Location"])).json()["status"] == "draft_created"
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_changelog_rollback_creates_one_new_observation(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, _ = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
    for commit, body, expected in (
        ("a", "A", 1),
        ("b", "B", 2),
        ("c", "A", 3),
        ("d", "A", 3),
        ("e", "B", 4),
        ("f", "A", 5),
    ):
        async with database_sessions.begin() as session:
            source = await session.get_one(Source, source.id)
            records = _changelog_records(
                "# Changelog\n\n## 2026-12-01 · Public API\n\n" + body + "\n",
                source.url.replace("/main/", f"/{commit * 40}/"),
                include_content=True,
            )
            snapshot = _snapshot(source)
            batch = SourceBatch(records, commit * 40, advance_cursor=True, initial_complete=True)
            await _import_read(session, snapshot, batch)
            await _import_read(session, snapshot, batch)
            [current] = await session.scalars(current_development_revisions([source]))
            assert current.text and current.text.endswith(body)
            assert current.observation_number == source.observation_number == expected
            assert source.cursor == commit * 40
