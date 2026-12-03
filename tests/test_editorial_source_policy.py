import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.models import Actor, Role
from aelev_media_engine.sources import editorial
from aelev_media_engine.sources.editorial import get_editorial_source, list_editorial_sources
from aelev_media_engine.sources.models import Source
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
    SOURCE_CREDENTIAL_OPERATION,
    SOURCE_REVISION_KIND,
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    import_source_batch,
    prepare_source_revision,
    register_source,
    revoke_source_access,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)
TG_ID = "-1001234567890"
TG_URL = "https://t.me/example_channel"


@pytest.fixture(autouse=True)
def editorial_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editorial, "utc_now", lambda: NOW)


@pytest.fixture
async def sessions(migrated_schema: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated_schema)
    try:
        yield create_sessions(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def editor(sessions: async_sessionmaker[AsyncSession]) -> Principal:
    principal = Principal(uuid4(), "test_editor", None, frozenset({Role.EDITOR}))
    async with sessions.begin() as session:
        session.add(
            Actor(
                id=principal.actor_id,
                login=principal.login,
                password_hash="test-irrelevant",
                enabled=True,
                created_at=NOW,
            )
        )
    return principal


async def _source(
    sessions: async_sessionmaker[AsyncSession],
    editor: Principal,
    *,
    adapter: str = "rss",
    external_id: str = "feed-1",
    url: str = "https://news.example.net/feed",
    kind: SourceKind = SourceKind.EXTERNAL,
    permissions: frozenset[SourceOperation] = frozenset({SourceOperation.STORE}),
) -> UUID:
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter=adapter,
                external_id=external_id,
                url=url,
                display_name="Publisher",
                kind=kind,
            ),
            principal=editor,
            now=NOW,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=permissions),
            editor,
            now=NOW,
        )
        await set_source_enabled(session, source.id, True, editor, kind=kind, now=NOW)
        return source.id


async def _import(
    sessions: async_sessionmaker[AsyncSession], source_id: UUID, *events: SourceImportEvent
) -> list[UUID]:
    async with sessions.begin() as session:
        result = await import_source_batch(
            session, SourceImportBatch(source_id=source_id, records=events), now=NOW
        )
        return [record.revision_id for record in result.records]


def _event(
    external_id: str,
    *,
    revision: str = "v1",
    url: str = "https://news.example.net/article",
    published_at: datetime | None = None,
    deleted: bool = False,
    telegram_protected_content: bool | None = None,
) -> SourceImportEvent:
    return SourceImportEvent(
        external_id=external_id,
        revision=revision,
        url=url,
        published_at=published_at,
        title="Raw upstream title",
        text="Raw upstream body",
        deleted=deleted,
        telegram_protected_content=telegram_protected_content,
    )


async def _prepare(sessions: async_sessionmaker[AsyncSession]) -> None:
    result = await run_batch(
        sessions,
        {SOURCE_REVISION_KIND: prepare_source_revision},
        clock=lambda: NOW,
    )
    assert result.failed == 0


async def test_selects_prepared_latest_and_keeps_the_original_publication_date(
    sessions: async_sessionmaker[AsyncSession], editor: Principal, migrated_schema: Settings
) -> None:
    source_id = await _source(sessions, editor)
    original_date = NOW - timedelta(days=10)
    original, expired, undated, deleted = await _import(
        sessions,
        source_id,
        _event("updated", published_at=original_date),
        _event("old", published_at=NOW - timedelta(days=14)),
        _event("undated"),
        _event("deleted", published_at=NOW),
    )
    await _prepare(sessions)
    current, _, _ = await _import(
        sessions,
        source_id,
        _event("updated", revision="v2", published_at=NOW),
        _event("old", revision="v2", published_at=NOW),
        _event("deleted", revision="v2", deleted=True),
    )
    async with sessions.begin() as session:
        assert [
            item.id for item in await list_editorial_sources(session, limit=20, view="manual")
        ] == [undated]
        for ineligible in (original, current, expired, deleted):
            with pytest.raises(SourceConflict):
                await get_editorial_source(session, ineligible)
        with pytest.raises(SourceNotFound):
            await get_editorial_source(session, uuid4())
    await _prepare(sessions)
    async with sessions.begin() as session:
        listed = await list_editorial_sources(session, limit=20, view="manual")
        assert [item.id for item in listed] == [current, undated]
        assert [
            item.id
            for item in await list_editorial_sources(session, limit=1, offset=1, view="manual")
        ] == [undated]
        selected = await get_editorial_source(session, current)
        assert selected == listed[0]
        assert selected.kind == SourceKind.EXTERNAL and not selected.can_forward
        assert selected.published_at == original_date
        assert selected.expires_at == original_date + timedelta(days=14)
        assert listed[1].expires_at is None and listed[1].published_at is None
        assert selected.source_name == "Publisher"
        assert not hasattr(selected, "title") and not hasattr(selected, "text")

    # У редакционного чтения отдельная SQL-проекция, хотя тело сохранено при импорте.
    engine = create_engine(migrated_schema)
    queries: list[str] = []

    def capture(connection: object, cursor: object, statement: str, *_: object) -> None:
        if "source_revisions" in statement:
            queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with create_sessions(engine).begin() as session:
            await list_editorial_sources(session, limit=2, view="manual")
            await get_editorial_source(session, current)
        assert queries
        for query in queries:
            # Признак наличия содержимого участвует в SQL, сами поля не возвращаются.
            metadata = query.replace("source_revisions.text IS NOT NULL", "").replace(
                "source_revisions.title IS NOT NULL", ""
            )
            assert ".text" not in metadata and ".title" not in metadata
    finally:
        await engine.dispose()


async def test_development_evidence_must_belong_to_the_confirmed_changelog(
    sessions: async_sessionmaker[AsyncSession], editor: Principal
) -> None:
    source_id = await _source(
        sessions,
        editor,
        adapter="github",
        external_id="31337",
        url="https://github.com/acme/engine/blob/main/docs/CHANGELOG.md",
        kind=SourceKind.DEVELOPMENT,
    )
    old = NOW - timedelta(days=90)
    snapshot = "a" * 40
    correct, wrong_repo, wrong_ref, wrong_path = await _import(
        sessions,
        source_id,
        _event(
            "ok",
            published_at=old,
            url=f"https://github.com/Acme/Engine/blob/{snapshot}/docs/CHANGELOG.md#L12-L16",
        ),
        _event(
            "different-repo", url=f"https://github.com/acme/other/blob/{snapshot}/docs/CHANGELOG.md"
        ),
        _event("moving", url="https://github.com/acme/engine/blob/main/docs/CHANGELOG.md"),
        _event("different-file", url=f"https://github.com/acme/engine/blob/{snapshot}/README.md"),
    )
    await _prepare(sessions)
    async with sessions.begin() as session:
        listed = await list_editorial_sources(session, limit=5)
        assert [item.id for item in listed] == [correct]
        selected = await get_editorial_source(session, correct)
        assert selected == listed[0]
        assert selected.kind == SourceKind.DEVELOPMENT and selected.published_at == old
        assert selected.expires_at is None and not selected.can_forward
        for foreign in (wrong_repo, wrong_ref, wrong_path):
            with pytest.raises(SourceConflict):
                await get_editorial_source(session, foreign)
        await update_source(
            session,
            source_id,
            SourceUpdate(
                url="https://github.com/acme/engine/blob/main/CHANGELOG.md",
                access=SourceAccess.PUBLIC,
            ),
            editor,
            now=NOW,
        )
        await set_source_enabled(
            session, source_id, True, editor, kind=SourceKind.DEVELOPMENT, now=NOW
        )
        with pytest.raises(SourceConflict):
            await get_editorial_source(session, correct)
        assert await list_editorial_sources(session, limit=5) == []


async def test_native_forward_needs_both_policies_and_the_same_observed_identity(
    sessions: async_sessionmaker[AsyncSession], editor: Principal
) -> None:
    source_id = await _source(sessions, editor, adapter="telegram", external_id=TG_ID, url=TG_URL)
    (legacy,) = await _import(sessions, source_id, _event(f"{TG_ID}:7", url=f"{TG_URL}/7"))
    async with sessions.begin() as session:
        await update_source(
            session, source_id, SourceUpdate(permissions=frozenset({SourceOperation.REUSE})), editor
        )
    valid, wrong_channel, wrong_post = await _import(
        sessions,
        source_id,
        _event(f"{TG_ID}:8", url=f"{TG_URL}/8", telegram_protected_content=False),
        _event("-1004444444444:9", url=f"{TG_URL}/9", telegram_protected_content=False),
        _event(f"{TG_ID}:10", url=f"{TG_URL}/999", telegram_protected_content=False),
    )
    await _prepare(sessions)
    async with sessions.begin() as session:
        listed = {
            item.id: item for item in await list_editorial_sources(session, limit=20, view="manual")
        }
        assert set(listed) == {legacy, valid, wrong_channel, wrong_post}
        assert listed[valid].can_forward
        assert all(not listed[key].can_forward for key in (legacy, wrong_channel, wrong_post))
        await update_source(
            session, source_id, SourceUpdate(permissions=frozenset()), editor, now=NOW
        )
        assert not (await get_editorial_source(session, valid)).can_forward
    async with sessions.begin() as session:
        # Имитируем смену устойчивого идентификатора при неизменном адресе канала.
        await session.execute(
            update(Source).where(Source.id == source_id).values(external_id="-1008888888888")
        )
        assert await list_editorial_sources(session, limit=20, view="manual") == []
        with pytest.raises(SourceConflict):
            await get_editorial_source(session, valid)


async def test_current_credential_and_locked_source_gate_final_selection(
    sessions: async_sessionmaker[AsyncSession], editor: Principal
) -> None:
    telegram_id = "-1997852516352"
    source_id = await _source(
        sessions, editor, adapter="telegram", external_id=telegram_id, url=TG_URL
    )
    vault = CredentialVault({"fixture": b"0" * 32}, "fixture")
    scope = CredentialScope("telegram", telegram_id, SOURCE_CREDENTIAL_OPERATION)
    async with sessions.begin() as session:
        credential_id = await vault.store(session, scope, SecretStr("fixture-only"), now=NOW)
        await update_source(
            session,
            source_id,
            SourceUpdate(
                access=SourceAccess.AUTHORIZED,
                credential_id=credential_id,
                permissions=frozenset({SourceOperation.REUSE}),
            ),
            editor,
            now=NOW,
        )
    (revision,) = await _import(
        sessions,
        source_id,
        _event(
            f"{telegram_id}:8",
            url="https://t.me/c/997852516352/8",
            telegram_protected_content=False,
        ),
    )
    await _prepare(sessions)
    async with sessions.begin() as session:
        called = await get_editorial_source(session, revision)
        assert called.can_forward and [called] == await list_editorial_sources(
            session, limit=20, view="manual"
        )
    async with sessions.begin() as session:
        await vault.revoke(session, credential_id, scope, now=NOW)
    async with sessions.begin() as session:
        assert await list_editorial_sources(session, limit=20, view="manual") == []
        with pytest.raises(SourcePermissionDenied):
            await get_editorial_source(session, revision)

    # Чтение, начатое во время отзыва доступа, проверяет состояние после блокировки.
    recent = await _source(sessions, editor, external_id="feed-2")
    (valid,) = await _import(sessions, recent, _event("new"))
    await _prepare(sessions)

    async def read() -> None:
        async with sessions.begin() as session:
            with pytest.raises(SourcePermissionDenied):
                await get_editorial_source(session, valid)

    async with sessions.begin() as writer:
        await revoke_source_access(writer, recent, now=NOW)
        observer = asyncio.create_task(read())
        await asyncio.sleep(0.05)
        assert not observer.done()
    await asyncio.wait_for(observer, 5)
