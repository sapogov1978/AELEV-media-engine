import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.security.access import principal_for_actor
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.models import Actor
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import (
    ManualImport,
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceImportResult,
    SourceKind,
    SourceOperation,
    SourceRevisionView,
    SourceStatus,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    SOURCE_CREDENTIAL_OPERATION,
    SOURCE_REVISION_KIND,
    SourceConflict,
    SourcePermissionDenied,
    development_history,
    get_source,
    import_manual_source,
    import_source_batch,
    prepare_source_revision,
    read_source_revisions,
    reconfigure_internal_source,
    register_source,
    require_source_permission,
    revoke_source_access,
    update_source,
)
from aelev_media_engine.worker import run_batch

_BASE = "/api/v1/sources/external"
_INTERNAL = "/api/v1/sources/internal"
_BOOTSTRAP = "test-only-bootstrap-for-source-registry"
_PASSWORD = "only-a-test-password-for-sources"


def _csrf(client: AsyncClient) -> dict[str, str]:
    return {CSRF_HEADER: client.cookies[CSRF_COOKIE]}


@pytest.fixture
async def editor_client(migrated_schema: Settings) -> AsyncIterator[AsyncClient]:
    app = create_app(migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP)}))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        response = await client.post(
            "/api/v1/auth/bootstrap",
            json={"login": "owner", "password": _PASSWORD, "bootstrap_token": _BOOTSTRAP},
        )
        assert response.status_code == 201, response.text
        response = await client.post(
            "/api/v1/auth/login", json={"login": "owner", "password": _PASSWORD}
        )
        assert response.status_code == 200
        yield client


async def _register(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession], name: str
) -> Source:
    principal = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="web", external_id=name, display_name=name, url=f"https://{name}.test/"
            ),
            principal=principal,
        )
        assert source.status == SourceStatus.CANDIDATE
        return source


async def _confirm(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    source_id: UUID,
    *permissions: SourceOperation,
) -> Source:
    principal = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        await update_source(
            session,
            source_id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=frozenset(permissions)),
            principal,
        )
    response = await client.put(
        f"{_BASE}/{source_id}/enabled", headers=_csrf(client), json={"enabled": True}
    )
    assert response.status_code == 200 and response.json()["enabled"], response.text
    async with sessions() as session:
        return await get_source(session, source_id)


async def _import(
    sessions: async_sessionmaker[AsyncSession], batch: SourceImportBatch
) -> SourceImportResult:
    async with sessions.begin() as session:
        return await import_source_batch(session, batch)


def _event(
    external_id: str,
    *,
    url: str = "https://source.test/article",
    published_at: datetime | None = None,
    text: str | None = None,
    revision: str = "v1",
    deleted: bool = False,
) -> SourceImportEvent:
    return SourceImportEvent(
        external_id=external_id,
        revision=revision,
        url=url,
        published_at=published_at,
        text=text,
        deleted=deleted,
    )


async def _revisions(
    sessions: async_sessionmaker[AsyncSession], source_id: UUID
) -> list[SourceRevisionView]:
    async with sessions.begin() as session:
        return await read_source_revisions(session, source_id, limit=100)


@pytest.mark.postgres
async def test_source_registry_authorization_and_history(
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    assert (await editor_client.post(_BASE, json={})).status_code == 403
    source = await _register(editor_client, database_sessions, "site")

    batch = SourceImportBatch(source_id=source.id, records=(_event("first", text="hidden"),))
    with pytest.raises(SourcePermissionDenied):
        await _import(database_sessions, batch)
    await _confirm(editor_client, database_sessions, source.id)
    await _import(database_sessions, batch)
    assert (await _revisions(database_sessions, source.id))[0].text is None

    principal = await editor_principal(editor_client, database_sessions)
    async with database_sessions.begin() as session:
        await update_source(
            session,
            source.id,
            SourceUpdate(
                permissions=frozenset(
                    {SourceOperation.VIEW, SourceOperation.STORE, SourceOperation.MODEL}
                )
            ),
            principal,
        )
    imported = await _import(
        database_sessions,
        SourceImportBatch(source_id=source.id, records=(_event("second", text="visible"),)),
    )
    assert [record.text for record in await _revisions(database_sessions, source.id)] == [
        "visible",
        None,
    ]

    async with database_sessions() as session:
        stored = await session.scalars(
            select(SourceRevision.text).order_by(SourceRevision.observation_number)
        )
        assert list(stored) == [None, "visible"]
        await require_source_permission(
            session,
            source.id,
            SourceOperation.MODEL,
            source_revision_id=imported.records[0].revision_id,
        )
        with pytest.raises(SourcePermissionDenied):
            await require_source_permission(session, source.id, SourceOperation.REUSE)

    delete = await _import(
        database_sessions,
        SourceImportBatch(
            source_id=source.id, records=(_event("second", revision="v2", deleted=True),)
        ),
    )
    assert delete.records[0].created
    assert all(record.text is None for record in await _revisions(database_sessions, source.id))
    async with database_sessions() as session:
        with pytest.raises(SourcePermissionDenied):
            await require_source_permission(
                session,
                source.id,
                SourceOperation.MODEL,
                source_revision_id=imported.records[0].revision_id,
            )

    disabled = await editor_client.put(
        f"{_BASE}/{source.id}/enabled", headers=_csrf(editor_client), json={"enabled": False}
    )
    assert disabled.status_code == 200 and not disabled.json()["enabled"]
    async with database_sessions.begin() as session:
        await revoke_source_access(session, source.id, principal=principal)
    archived = await editor_client.delete(f"{_BASE}/{source.id}", headers=_csrf(editor_client))
    assert archived.status_code == 204
    assert (await editor_client.get(f"{_BASE}/{source.id}")).status_code == 404
    async with database_sessions() as session:
        changes = list(
            await session.scalars(
                select(SourceHistory)
                .where(SourceHistory.source_id == source.id)
                .order_by(SourceHistory.version.desc())
            )
        )
    assert [change.action for change in changes] == [
        "archived",
        "access_revoked",
        "disabled",
        "updated",
        "enabled",
        "confirmed",
        "registered",
    ]
    assert all(change.actor_id for change in changes)
    assert all(record.text is None for record in await _revisions(database_sessions, source.id))
    assert changes[1].settings["access"] == "revoked"

    readable = await _register(editor_client, database_sessions, "readable")
    readable = await _confirm(editor_client, database_sessions, readable.id)
    create_author = await editor_client.post(
        "/api/v1/auth/actors",
        headers=_csrf(editor_client),
        json={"login": "author", "password": _PASSWORD, "roles": ["operator"]},
    )
    assert create_author.status_code == 201
    login_author = await editor_client.post(
        "/api/v1/auth/login", json={"login": "author", "password": _PASSWORD}
    )
    assert login_author.status_code == 200
    readable_url = f"{_BASE}/{readable.id}"
    expected = {
        "id": str(readable.id),
        "url": readable.url,
        "display_name": readable.display_name,
        "enabled": True,
    }
    listing = await editor_client.get(_BASE)
    assert listing.status_code == 200 and listing.json() == [expected]
    visible = await editor_client.get(readable_url)
    assert visible.status_code == 200 and visible.json() == expected

    for method, path, body in (
        ("POST", _BASE, {"url": readable.url}),
        ("PATCH", readable_url, {"url": readable.url}),
        ("PUT", f"{readable_url}/enabled", {"enabled": False}),
        ("DELETE", readable_url, None),
    ):
        denied = await editor_client.request(method, path, headers=_csrf(editor_client), json=body)
        assert denied.status_code == 403, denied.text
    assert (await editor_client.get(readable_url)).json() == expected


@pytest.mark.postgres
async def test_manual_import_metadata_and_idempotent_preparation(
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    link = {"source_name": "Издание", "url": "https://example.test/news/1"}
    actor_id = UUID((await editor_client.get("/api/v1/auth/session")).json()["actor"]["actor_id"])
    results = []
    for _ in range(2):
        async with database_sessions.begin() as session:
            actor = await session.get(Actor, actor_id)
            assert actor is not None
            principal = await principal_for_actor(session, actor)
            results.append(
                await import_manual_source(session, ManualImport.model_validate(link), principal)
            )
    first, second = results
    assert first.source_id == second.source_id
    assert first.records[0].revision_id == second.records[0].revision_id
    assert first.records[0].job_id == second.records[0].job_id
    assert (first.records[0].created, second.records[0].created) == (True, False)
    async with database_sessions() as session:
        source = await get_source(session, first.source_id)
        assert source.access == SourceAccess.EDITOR_PROVIDED
    revision = (await _revisions(database_sessions, source.id))[0]
    assert revision.source_name == link["source_name"]
    assert revision.url == link["url"]
    assert revision.published_at is None
    assert revision.prepared_at is None

    result = await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    assert result.claimed == result.succeeded == 1
    prepared_at = (await _revisions(database_sessions, source.id))[0].prepared_at
    assert prepared_at is not None
    async with database_sessions.begin() as session:
        await prepare_source_revision(
            session,
            Lease(
                first.records[0].job_id,
                SOURCE_REVISION_KIND,
                {"revision_id": str(first.records[0].revision_id)},
                uuid4(),
                utc_now() + timedelta(minutes=1),
            ),
        )
    assert (await _revisions(database_sessions, source.id))[0].prepared_at == prepared_at


@pytest.mark.postgres
async def test_development_history_supports_69_repositories_and_reads_each_after_import(
    editor_client: AsyncClient, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    actor_id = UUID((await editor_client.get("/api/v1/auth/session")).json()["actor"]["actor_id"])
    async with database_sessions.begin() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        principal = await principal_for_actor(session, actor)
        repositories = []
        names = ("repo-b", "repo-a", "repo-c", "repo-d", "repo-e", "repo-z") + tuple(
            f"repo-extra-{index:02d}" for index in range(63)
        )
        identifiers = {name: str(1000 + index) for index, name in enumerate(sorted(names))}
        for name in names:
            draft = SourceDraft(
                adapter="github",
                external_id=identifiers[name],
                display_name=name,
                url=f"https://github.com/aelev/{name}/blob/main/CHANGELOG.md",
                kind=SourceKind.DEVELOPMENT,
            )
            source = await register_source(session, draft, principal=principal)
            repositories.append(
                await reconfigure_internal_source(session, source.id, draft, principal)
            )
    for source in repositories:
        enabled = await editor_client.put(
            f"{_INTERNAL}/{source.id}/enabled", headers=_csrf(editor_client), json={"enabled": True}
        )
        assert enabled.status_code == 200
    earlier = datetime(2026, 11, 1, tzinfo=UTC)
    shared = datetime(2026, 11, 2, tzinfo=UTC)
    async with database_sessions.begin() as session:
        waiting = await development_history(session, limit=100)
    assert not waiting.available and (waiting.confirmed, waiting.completed) == (69, 0)

    pending = repositories[4]
    await _import(
        database_sessions,
        SourceImportBatch(
            source_id=pending.id,
            records=(_event("unverified-date"),),
            advance_cursor=True,
            next_cursor="cursor-partial",
        ),
    )
    for index, source in enumerate(repositories[:4]):
        await _import(
            database_sessions,
            SourceImportBatch(
                source_id=source.id,
                records=(_event("entry", published_at=earlier if index == 2 else shared),),
                advance_cursor=True,
                next_cursor=f"cursor-{index}",
                initial_complete=True,
            ),
        )
        if index == 0:
            async with database_sessions.begin() as session:
                first = await development_history(session, limit=100)
            assert first.available and (first.confirmed, first.completed) == (69, 1)
            assert [item.source_name for item in first.events] == ["repo-b"]
            assert not first.undated
    async with database_sessions.begin() as session:
        state = await development_history(session, limit=100)
    assert state.available and (state.confirmed, state.completed) == (69, 4)
    assert len(state.events) == 4
    assert not state.undated

    await _import(
        database_sessions,
        SourceImportBatch(
            source_id=pending.id,
            records=(),
            expected_cursor="cursor-partial",
            advance_cursor=True,
            next_cursor="cursor-final",
            initial_complete=True,
        ),
    )
    async with database_sessions.begin() as session:
        ready = await development_history(session, limit=100)
    assert ready.available
    assert [item.source_name for item in ready.events] == ["repo-c", "repo-a", "repo-b", "repo-d"]
    assert [item.external_id for item in ready.undated] == ["unverified-date"]

    async with database_sessions.begin() as session:
        paused = await revoke_source_access(session, pending.id)
        assert paused.status == SourceStatus.PAUSED
        assert paused.access == SourceAccess.REVOKED
        assert paused.cursor == "cursor-final"
        assert paused.initial_completed_at is not None
        public = await development_history(session, limit=100)
    assert public.available and (public.confirmed, public.completed) == (68, 4)
    assert public.events == ready.events and not public.undated
    assert (await _revisions(database_sessions, pending.id))[0].external_id == "unverified-date"

    denied = await editor_client.put(
        f"{_INTERNAL}/{pending.id}/enabled", headers=_csrf(editor_client), json={"enabled": True}
    )
    assert denied.status_code == 409


@pytest.mark.postgres
async def test_source_import_deduplication_and_atomic_rollback(
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    registered = await _register(editor_client, database_sessions, "versions")
    source = await _confirm(editor_client, database_sessions, registered.id)
    original_date = datetime(2026, 11, 1, tzinfo=UTC)
    first_event = _event("article", published_at=original_date)
    batch = SourceImportBatch(
        source_id=source.id,
        records=(first_event,),
        advance_cursor=True,
        next_cursor="page-two",
        expected_version=source.policy_version,
    )
    simultaneous = await asyncio.gather(
        _import(database_sessions, batch), _import(database_sessions, batch)
    )
    first, second = sorted(simultaneous, key=lambda item: not item.records[0].created)
    assert first.records[0].created and not second.records[0].created
    assert first.records[0].revision_id == second.records[0].revision_id
    assert first.records[0].job_id == second.records[0].job_id

    # Перемещение неизменной записи в другой commit сохраняет первое доказательство.
    replay = await _import(
        database_sessions,
        SourceImportBatch(
            source_id=source.id,
            records=(
                _event(
                    "article", url="https://source.test/another-commit", published_at=original_date
                ),
            ),
        ),
    )
    assert replay.records[0].revision_id == first.records[0].revision_id
    assert (await _revisions(database_sessions, source.id))[0].url == first_event.url

    wrong = SourceImportBatch(
        source_id=source.id,
        records=(
            _event("uncommitted"),
            _event("article", published_at=original_date + timedelta(days=1)),
        ),
        advance_cursor=True,
        expected_cursor="page-two",
        next_cursor="page-three",
        initial_complete=True,
    )
    with pytest.raises(SourceConflict):
        await _import(database_sessions, wrong)
    async with database_sessions() as session:
        current = await get_source(session, source.id)
        assert current.cursor == "page-two"
        assert current.initial_completed_at is None
    assert len(await _revisions(database_sessions, source.id)) == 1
    async with database_sessions.begin() as session:
        # Callback может признать транспортную доставку, обработав конфликт импорта отдельно.
        with pytest.raises(SourceConflict):
            await import_source_batch(session, wrong)
        assert await session.scalar(select(func.count()).select_from(Job)) == 1
        assert await session.scalar(select(func.count()).select_from(SourceRevision)) == 1
        assert await session.scalar(select(func.count()).select_from(SourceHistory)) == 3


@pytest.mark.postgres
async def test_source_authorized_access_checks_credential_scope_and_revocation(
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    source = await _register(editor_client, database_sessions, "private-source")
    vault = CredentialVault({"v1": b"\x15" * 32}, active_version="v1")
    wrong_scope = CredentialScope("web", "different", SOURCE_CREDENTIAL_OPERATION)
    scope = CredentialScope("web", source.external_id, SOURCE_CREDENTIAL_OPERATION)
    async with database_sessions.begin() as session:
        wrong_id = await vault.store(session, wrong_scope, SecretStr("different-account"))
        credential_id = await vault.store(session, scope, SecretStr("test-token-source-only"))
    principal = await editor_principal(editor_client, database_sessions)
    async with database_sessions.begin() as session:
        with pytest.raises(SourcePermissionDenied):
            await update_source(
                session,
                source.id,
                SourceUpdate(access=SourceAccess.AUTHORIZED, credential_id=wrong_id),
                principal,
            )
    async with database_sessions.begin() as session:
        await update_source(
            session,
            source.id,
            SourceUpdate(
                access=SourceAccess.AUTHORIZED,
                credential_id=credential_id,
                permissions=frozenset({SourceOperation.VIEW, SourceOperation.STORE}),
            ),
            principal,
        )
    activated = await editor_client.put(
        f"{_BASE}/{source.id}/enabled", headers=_csrf(editor_client), json={"enabled": True}
    )
    assert activated.status_code == 200 and activated.json()["enabled"]
    assert "test-token-source-only" not in activated.text
    assert str(credential_id) not in activated.text
    async with database_sessions() as session:
        await require_source_permission(session, source.id, SourceOperation.VIEW)

    batch = SourceImportBatch(
        source_id=source.id,
        records=(_event("fetched-before-revocation", text="Полученный материал"),),
        advance_cursor=True,
        next_cursor="after-first-page",
        initial_complete=True,
    )
    async with database_sessions.begin() as session:
        await vault.revoke(session, credential_id, scope)
        # Пока отзыв удерживает строку учётной записи, импорт ждёт его фиксации.
        pending_import = asyncio.create_task(_import(database_sessions, batch))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending_import), 0.2)
    with pytest.raises(SourcePermissionDenied):
        await asyncio.wait_for(pending_import, 5)

    async with database_sessions() as session:
        with pytest.raises(SourcePermissionDenied):
            await require_source_permission(session, source.id, SourceOperation.VIEW)
        current = await get_source(session, source.id)
        assert current.cursor is None
        assert current.initial_completed_at is None
        assert current.last_read_at is None
        assert await session.scalar(select(func.count()).select_from(SourceRevision)) == 0
        assert await session.scalar(select(func.count()).select_from(Job)) == 0


@pytest.mark.postgres
async def test_source_migration_preserves_existing_queue(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0003_inbound_events")
    probe = ("aelev_media_engine", "enqueue-probe", "--key", "before-source-registry")
    before = json.loads(run_cli(postgres_schema, *probe))
    run_cli(postgres_schema, "alembic", "upgrade", "head")
    run_cli(postgres_schema, "alembic", "check")
    assert json.loads(run_cli(postgres_schema, *probe)) == {"id": before["id"], "created": False}


@pytest.mark.postgres
async def test_changing_source_url_restarts_import_and_revokes_old_content_access(
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    source = await _register(editor_client, database_sessions, "initial-origin")
    permissions = (SourceOperation.VIEW, SourceOperation.STORE, SourceOperation.MODEL)
    await _confirm(editor_client, database_sessions, source.id, *permissions)
    imported = await _import(
        database_sessions,
        SourceImportBatch(
            source_id=source.id,
            records=(_event("item", text="previous origin"),),
            advance_cursor=True,
            next_cursor="old-cursor",
            initial_complete=True,
        ),
    )
    principal = await editor_principal(editor_client, database_sessions)
    async with database_sessions.begin() as session:
        changed = await update_source(
            session, source.id, SourceUpdate(url="https://replacement.test/"), principal
        )
        assert changed.status == SourceStatus.PAUSED
        assert changed.cursor is None
        assert changed.initial_completed_at is None
    await _confirm(editor_client, database_sessions, source.id, *permissions)
    historical = (await _revisions(database_sessions, source.id))[0]
    assert historical.id == imported.records[0].revision_id and historical.text is None
    async with database_sessions() as session:
        with pytest.raises(SourcePermissionDenied):
            await require_source_permission(
                session,
                source.id,
                SourceOperation.MODEL,
                source_revision_id=historical.id,
            )


@pytest.mark.postgres
async def test_cli_sets_specific_development_analysis_permission(
    migrated_schema: Settings,
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repository = "https://github.com/AELEV/Public-Component"
    principal = await editor_principal(editor_client, database_sessions)
    async with database_sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                kind=SourceKind.DEVELOPMENT,
                adapter="github",
                external_id="working-example",
                display_name="Example",
                url=f"{repository}/blob/main/CHANGELOG.md",
            ),
            principal=principal,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=frozenset({SourceOperation.VIEW})),
            principal,
        )
    args = ("aelev_media_engine", "source-analysis", "internal", repository, "--editor", "owner")
    assert json.loads(run_cli(migrated_schema, *args, "--allow"))["analysis_allowed"]
    assert json.loads(run_cli(migrated_schema, *args, "--allow"))["analysis_allowed"]
    async with database_sessions() as session:
        current = await get_source(session, source.id)
        assert current.status == SourceStatus.CANDIDATE
        assert set(current.permissions) == {"view", "store", "model"}
        version = current.policy_version

    assert not json.loads(run_cli(migrated_schema, *args, "--deny"))["analysis_allowed"]
    async with database_sessions() as session:
        current = await get_source(session, source.id)
        assert set(current.permissions) == {"view", "store"}
        assert current.policy_version == version + 1
        audit = await session.get(SourceHistory, (source.id, current.policy_version))
        assert audit is not None and audit.actor_id == principal.actor_id


@pytest.mark.postgres
async def test_cli_sets_external_analysis_for_the_registered_address(
    migrated_schema: Settings,
    editor_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    source = await _register(editor_client, database_sessions, "editorial-feed")
    await _confirm(editor_client, database_sessions, source.id, SourceOperation.VIEW)
    response = run_cli(
        migrated_schema,
        "aelev_media_engine",
        "source-analysis",
        "external",
        source.url,
        "--editor",
        "owner",
        "--allow",
    )
    assert json.loads(response)["analysis_allowed"] is True
    async with database_sessions() as session:
        current = await get_source(session, source.id)
        assert current.status == SourceStatus.ACTIVE
        assert set(current.permissions) == {"view", "store", "model"}
