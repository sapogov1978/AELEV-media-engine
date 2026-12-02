import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, TypeAdapter
from sqlalchemy import func, select

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER
from aelev_media_engine.sources.models import SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import (
    DevelopmentHistory,
    SourceAccess,
    SourceHistoryView,
    SourceImportBatch,
    SourceImportEvent,
    SourceImportResult,
    SourceKind,
    SourceOperation,
    SourceRevisionView,
    SourceStatus,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SOURCE_CREDENTIAL_OPERATION,
    SOURCE_REVISION_KIND,
    SourceConflict,
    SourcePermissionDenied,
    import_source_batch,
    prepare_source_revision,
    require_source_permission,
)
from aelev_media_engine.worker import run_batch

_BASE = "/api/v1/sources"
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
    client: AsyncClient, name: str, *, kind: SourceKind = SourceKind.EXTERNAL
) -> SourceView:
    development = kind is SourceKind.DEVELOPMENT
    response = await client.post(
        _BASE,
        headers=_csrf(client),
        json={
            "adapter": "github" if development else "web",
            "external_id": name,
            "display_name": name,
            "kind": kind.value,
            "url": f"https://github.com/aelev/{name}" if development else f"https://{name}.test/",
        },
    )
    assert response.status_code == 201, response.text
    registered = SourceView.model_validate(response.json())
    assert registered.status is SourceStatus.CANDIDATE
    return registered


async def _confirm(
    client: AsyncClient, source_id: UUID, *permissions: SourceOperation
) -> SourceView:
    response = await client.post(
        f"{_BASE}/{source_id}/confirm",
        headers=_csrf(client),
        json={"access": "public", "permissions": [permission.value for permission in permissions]},
    )
    assert response.status_code == 200, response.text
    return SourceView.model_validate(response.json())


async def _import(client: AsyncClient, batch: SourceImportBatch) -> SourceImportResult:
    response = await client.post(
        f"{_BASE}/{batch.source_id}/import",
        headers=_csrf(client),
        json=batch.model_dump(mode="json"),
    )
    assert response.status_code == 202, response.text
    return SourceImportResult.model_validate(response.json())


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


async def _revisions(client: AsyncClient, source_id: UUID) -> list[SourceRevisionView]:
    response = await client.get(f"{_BASE}/{source_id}/revisions")
    assert response.status_code == 200, response.text
    return TypeAdapter(list[SourceRevisionView]).validate_python(response.json())


@pytest.mark.postgres
async def test_source_registry_authorization_and_history(
    editor_client: AsyncClient, migrated_schema: Settings
) -> None:
    assert (await editor_client.post(_BASE, json={})).status_code == 403
    source = await _register(editor_client, "site")

    # До подтверждения нормализованный пакет редактора не принимается.
    batch = SourceImportBatch(source_id=source.id, records=(_event("first", text="hidden"),))
    response = await editor_client.post(
        f"{_BASE}/{source.id}/import",
        headers=_csrf(editor_client),
        json=batch.model_dump(mode="json"),
    )
    assert response.status_code == 403
    await _confirm(editor_client, source.id)
    await _import(editor_client, batch)
    assert (await _revisions(editor_client, source.id))[0].text is None

    update = await editor_client.patch(
        f"{_BASE}/{source.id}",
        headers=_csrf(editor_client),
        json={"permissions": ["view", "store", "model"]},
    )
    assert update.status_code == 200, update.text
    imported = await _import(
        editor_client,
        SourceImportBatch(source_id=source.id, records=(_event("second", text="visible"),)),
    )
    assert [record.text for record in await _revisions(editor_client, source.id)] == [
        "visible",
        None,
    ]

    engine = create_engine(migrated_schema)
    try:
        sessions = create_sessions(engine)
        async with sessions() as session:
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
            editor_client,
            SourceImportBatch(
                source_id=source.id, records=(_event("second", revision="v2", deleted=True),)
            ),
        )
        assert delete.records[0].created
        assert all(record.text is None for record in await _revisions(editor_client, source.id))
        async with sessions() as session:
            with pytest.raises(SourcePermissionDenied):
                await require_source_permission(
                    session,
                    source.id,
                    SourceOperation.MODEL,
                    source_revision_id=imported.records[0].revision_id,
                )
    finally:
        await engine.dispose()

    for action, expected in (
        ("pause", SourceStatus.PAUSED),
        ("revoke", SourceStatus.PAUSED),
        ("archive", SourceStatus.ARCHIVED),
    ):
        response = await editor_client.post(
            f"{_BASE}/{source.id}/{action}", headers=_csrf(editor_client)
        )
        assert response.status_code == 200, response.text
        assert SourceView.model_validate(response.json()).status is expected
    history = await editor_client.get(f"{_BASE}/{source.id}/history")
    changes = TypeAdapter(list[SourceHistoryView]).validate_python(history.json())
    assert [change.action for change in changes] == [
        "archived",
        "access_revoked",
        "paused",
        "updated",
        "confirmed",
        "registered",
    ]
    assert all(change.actor_id for change in changes)
    assert all(record.text is None for record in await _revisions(editor_client, source.id))
    assert changes[1].settings["access"] == "revoked"

    create_author = await editor_client.post(
        "/api/v1/auth/actors",
        headers=_csrf(editor_client),
        json={"login": "author", "password": _PASSWORD, "roles": ["author"]},
    )
    assert create_author.status_code == 201
    login_author = await editor_client.post(
        "/api/v1/auth/login", json={"login": "author", "password": _PASSWORD}
    )
    assert login_author.status_code == 200
    assert (await editor_client.get(_BASE)).status_code == 403


@pytest.mark.postgres
async def test_manual_import_metadata_and_idempotent_preparation(
    editor_client: AsyncClient, migrated_schema: Settings
) -> None:
    link = {"source_name": "Издание", "url": "https://example.test/news/1"}
    results = []
    for _ in range(2):
        response = await editor_client.post(
            f"{_BASE}/manual-import", headers=_csrf(editor_client), json=link
        )
        assert response.status_code == 202, response.text
        results.append(SourceImportResult.model_validate(response.json()))
    first, second = results
    assert first.source_id == second.source_id
    assert first.records[0].revision_id == second.records[0].revision_id
    assert first.records[0].job_id == second.records[0].job_id
    assert (first.records[0].created, second.records[0].created) == (True, False)
    source = SourceView.model_validate(
        (await editor_client.get(f"{_BASE}/{first.source_id}")).json()
    )
    assert source.access is SourceAccess.EDITOR_PROVIDED
    revision = (await _revisions(editor_client, source.id))[0]
    assert revision.source_name == link["source_name"]
    assert revision.url == link["url"]
    assert revision.published_at is None
    assert revision.prepared_at is None

    engine = create_engine(migrated_schema)
    try:
        sessions = create_sessions(engine)
        result = await run_batch(sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
        assert result.claimed == result.succeeded == 1
        prepared_at = (await _revisions(editor_client, source.id))[0].prepared_at
        assert prepared_at is not None
        async with sessions.begin() as session:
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
        assert (await _revisions(editor_client, source.id))[0].prepared_at == prepared_at
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_development_history_waits_for_the_fifth_and_rechecks_publicity(
    editor_client: AsyncClient,
) -> None:
    repositories = [
        await _confirm(
            editor_client,
            (await _register(editor_client, name, kind=SourceKind.DEVELOPMENT)).id,
        )
        for name in ("repo-b", "repo-a", "repo-c", "repo-d", "repo-e")
    ]
    earlier = datetime(2026, 11, 1, tzinfo=UTC)
    shared = datetime(2026, 11, 2, tzinfo=UTC)
    for index, source in enumerate(repositories[:4]):
        await _import(
            editor_client,
            SourceImportBatch(
                source_id=source.id,
                records=(_event("entry", published_at=earlier if index == 2 else shared),),
                advance_cursor=True,
                next_cursor=f"cursor-{index}",
                initial_complete=True,
            ),
        )
    response = await editor_client.get(f"{_BASE}/development")
    state = DevelopmentHistory.model_validate(response.json())
    assert not state.available
    assert (state.confirmed, state.completed, state.required) == (5, 4, 5)
    assert not state.events
    assert not state.undated

    fifth = repositories[4]
    await _import(
        editor_client,
        SourceImportBatch(
            source_id=fifth.id,
            records=(_event("unverified-date"),),
            advance_cursor=True,
            next_cursor="cursor-final",
            initial_complete=True,
        ),
    )
    response = await editor_client.get(f"{_BASE}/development")
    ready = DevelopmentHistory.model_validate(response.json())
    assert ready.available
    assert [item.source_external_id for item in ready.events] == [
        "repo-c",
        "repo-a",
        "repo-b",
        "repo-d",
    ]
    assert [item.external_id for item in ready.undated] == ["unverified-date"]

    sixth = await _register(editor_client, "repo-extra", kind=SourceKind.DEVELOPMENT)
    conflict = await editor_client.post(
        f"{_BASE}/{sixth.id}/confirm", headers=_csrf(editor_client), json={"access": "public"}
    )
    assert conflict.status_code == 409

    response = await editor_client.post(f"{_BASE}/{fifth.id}/revoke", headers=_csrf(editor_client))
    paused = SourceView.model_validate(response.json())
    assert paused.status is SourceStatus.PAUSED
    assert paused.access is SourceAccess.REVOKED
    assert paused.cursor == "cursor-final"
    assert paused.initial_completed_at is not None
    public = DevelopmentHistory.model_validate(
        (await editor_client.get(f"{_BASE}/development")).json()
    )
    assert not public.available and not public.events and not public.undated
    assert (await _revisions(editor_client, fifth.id))[0].external_id == "unverified-date"


@pytest.mark.postgres
async def test_source_import_deduplication_and_atomic_rollback(
    editor_client: AsyncClient, migrated_schema: Settings
) -> None:
    source = await _confirm(editor_client, (await _register(editor_client, "versions")).id)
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
        _import(editor_client, batch), _import(editor_client, batch)
    )
    first, second = sorted(simultaneous, key=lambda item: not item.records[0].created)
    assert first.records[0].created and not second.records[0].created
    assert first.records[0].revision_id == second.records[0].revision_id
    assert first.records[0].job_id == second.records[0].job_id

    # Перемещение неизменной записи в другой commit сохраняет первое доказательство.
    replay = await _import(
        editor_client,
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
    assert (await _revisions(editor_client, source.id))[0].url == first_event.url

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
    conflict = await editor_client.post(
        f"{_BASE}/{source.id}/import",
        headers=_csrf(editor_client),
        json=wrong.model_dump(mode="json"),
    )
    assert conflict.status_code == 409
    current = SourceView.model_validate((await editor_client.get(f"{_BASE}/{source.id}")).json())
    assert current.cursor == "page-two"
    assert current.initial_completed_at is None
    assert len(await _revisions(editor_client, source.id)) == 1
    engine = create_engine(migrated_schema)
    try:
        sessions = create_sessions(engine)
        async with sessions.begin() as session:
            # Callback может признать транспортную доставку, обработав конфликт импорта отдельно.
            with pytest.raises(SourceConflict):
                await import_source_batch(session, wrong)
            assert await session.scalar(select(func.count()).select_from(Job)) == 1
            assert await session.scalar(select(func.count()).select_from(SourceRevision)) == 1
            assert await session.scalar(select(func.count()).select_from(SourceHistory)) == 2
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_source_authorized_access_checks_credential_scope_and_revocation(
    editor_client: AsyncClient, migrated_schema: Settings
) -> None:
    source = await _register(editor_client, "private-source")
    vault = CredentialVault({"v1": b"\x15" * 32}, active_version="v1")
    engine = create_engine(migrated_schema)
    try:
        sessions = create_sessions(engine)
        wrong_scope = CredentialScope("web", "different", SOURCE_CREDENTIAL_OPERATION)
        scope = CredentialScope("web", source.external_id, SOURCE_CREDENTIAL_OPERATION)
        async with sessions.begin() as session:
            wrong_id = await vault.store(session, wrong_scope, SecretStr("different-account"))
            credential_id = await vault.store(session, scope, SecretStr("test-token-source-only"))
        for item, expected in ((wrong_id, 403), (credential_id, 200)):
            response = await editor_client.post(
                f"{_BASE}/{source.id}/confirm",
                headers=_csrf(editor_client),
                json={"access": "authorized", "credential_id": str(item), "permissions": ["view"]},
            )
            assert response.status_code == expected, response.text
            assert "test-token-source-only" not in response.text
            assert str(item) not in response.text
        async with sessions() as session:
            await require_source_permission(session, source.id, SourceOperation.VIEW)
        async with sessions.begin() as session:
            await vault.revoke(session, credential_id, scope)
        async with sessions() as session:
            with pytest.raises(SourcePermissionDenied):
                await require_source_permission(session, source.id, SourceOperation.VIEW)
    finally:
        await engine.dispose()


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
    editor_client: AsyncClient, migrated_schema: Settings
) -> None:
    source = await _register(editor_client, "initial-origin")
    permissions = (SourceOperation.VIEW, SourceOperation.STORE, SourceOperation.MODEL)
    await _confirm(editor_client, source.id, *permissions)
    imported = await _import(
        editor_client,
        SourceImportBatch(
            source_id=source.id,
            records=(_event("item", text="previous origin"),),
            advance_cursor=True,
            next_cursor="old-cursor",
            initial_complete=True,
        ),
    )
    response = await editor_client.patch(
        f"{_BASE}/{source.id}",
        headers=_csrf(editor_client),
        json={"url": "https://replacement.test/"},
    )
    assert response.status_code == 200, response.text
    changed = SourceView.model_validate(response.json())
    assert changed.status is SourceStatus.PAUSED
    assert changed.cursor is None
    assert changed.initial_completed_at is None
    await _confirm(editor_client, source.id, *permissions)
    historical = (await _revisions(editor_client, source.id))[0]
    assert historical.id == imported.records[0].revision_id and historical.text is None
    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine)() as session:
            with pytest.raises(SourcePermissionDenied):
                await require_source_permission(
                    session,
                    source.id,
                    SourceOperation.MODEL,
                    source_revision_id=historical.id,
                )
    finally:
        await engine.dispose()
