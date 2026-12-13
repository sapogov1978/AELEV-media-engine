from datetime import timedelta
from uuid import UUID

import pytest
from conftest import editor_principal, run_cli
from httpx import AsyncClient
from sqlalchemy import select
from test_automatic_worker import _prepare_intent
from test_control_delivery_worker import ControlAdapterFixture
from test_editorial_api import _editorial_token
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.config import Settings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
    get_automatic_delivery_status,
)
from aelev_media_engine.publication.control_route_models import ControlApproval
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    propose_control_route,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_worker import (
    CONTROL_DELIVERY_KIND,
    build_control_delivery_handler,
    enqueue_control_delivery,
)
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_CHANNELS = "/api/v1/channels"


async def test_delete_is_versioned_and_does_not_retarget_existing_drafts(
    publication_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    payload = _platform("Старая площадка", "old")
    platform = await _register(client, payload)
    other = await _register(client, _platform("Другая", "other"))
    await _qualify_fixture_routes(database_sessions, platform)
    draft = await _new_draft(client, "Проверка удаления площадки.")
    await _approve_texts(client, database_sessions, draft)
    preview = await _choose(client, draft, 0, [platform["name"]])
    approval = await _confirm(client, draft, preview["preview_token"])
    path = f"{_CHANNELS}/{platform['id']}"
    headers = csrf(client)
    operator = await _editorial_token(client, "another-author")
    assert (await client.delete(path + "?version=1", headers=operator)).status_code == 403
    assert (await client.delete(path + "?version=1")).status_code == 403
    assert (await client.delete(path, headers=headers)).status_code == 422
    assert (await client.delete(path + "?version=2", headers=headers)).status_code == 409
    response = await client.delete(path + "?version=1", headers=headers)
    assert response.status_code == 204, response.text
    assert (await client.delete(path + "?version=1", headers=headers)).status_code == 404
    edit = await client.put(path, headers=headers, json={**payload, "expected_version": 2})
    assert edit.status_code == 404
    assert (await client.get(_CHANNELS)).json() == [other]
    requests = (await client.get(_CHANNELS + "/adapter-requests")).json()
    assert [r["platform_id"] for r in requests] == [other["id"]]
    assert (await client.get("/api/v1/content/media-plan/platforms")).json() == []
    feed = (await client.get("/api/v1/content/feed")).json()
    assert [p["id"] for p in feed["platforms"]] == [other["id"]]
    replacement = await _register(client, _platform(platform["name"], "new"))
    assert replacement["id"] != platform["id"]
    assert (await client.post(_CHANNELS, headers=headers, json=payload)).status_code == 409
    again = (await client.get(f"/api/v1/approvals/{draft}")).json()
    assert again["blocker"] == "unavailable_platforms"
    assert again["selected_platform_names"] == []
    assert again["targets"] == []
    assert again["approval"]["targets"] == approval["targets"]
    assert not again["approval"]["current"]
    async with database_sessions() as session:
        archived = await session.get_one(Platform, UUID(platform["id"]))
        assert archived.deleted_at and not archived.enabled
        assert not any(d.enabled for d in archived.destinations)
        audits = await session.scalars(
            select(SecurityAudit).where(
                SecurityAudit.subject_id == archived.id,
                SecurityAudit.action == "publication.platform_deleted",
            )
        )
        assert audits.one().actor_id is not None


async def test_delete_waits_for_reserved_control_post(
    publication_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Проверка", "reserved"))
    now = utc_now()
    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            UUID(platform["destinations"][0]["id"]),
            adapter_key="stand",
            credential_ref="media/control/ru",
            now=now,
        )
        approval = await approve_control_route(
            session,
            editor,
            route.id,
            ControlApprovalInput(
                expected_route_token=route.route_token, scheduled_at=now, text="Проверка"
            ),
        )
        await reserve_control_attempt(session, approval.id, now=now + timedelta(seconds=1))
    response = await client.delete(f"{_CHANNELS}/{platform['id']}?version=1", headers=csrf(client))
    assert response.status_code == 409
    assert "Отправка ещё не завершена" in response.json()["detail"]
    assert (await client.get(_CHANNELS)).json()[0]["enabled"]


async def test_platform_migration_keeps_existing_rows_and_prevents_resurrection(
    publication_client: AsyncClient,
    migrated_schema: Settings,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, {**_platform("Старая", "old"), "enabled": False})
    previous = "0076_five_draft_tags"
    run_cli(migrated_schema, "alembic", "downgrade", previous)
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(_CHANNELS)).json() == [platform]
    response = await client.delete(f"{_CHANNELS}/{platform['id']}?version=1", headers=csrf(client))
    assert response.status_code == 204
    with pytest.raises(AssertionError, match="Откат вернёт удалённые площадки"):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert (await client.get(_CHANNELS)).json() == []


async def test_delete_cancels_queued_deliveries_before_the_first_send(
    publication_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    client = publication_client
    intent_id = await _prepare_intent(client, database_sessions)
    [platform] = (await client.get(_CHANNELS)).json()
    editor = await editor_principal(client, database_sessions)
    now = utc_now()
    async with database_sessions.begin() as session:
        target = next(d for d in platform["destinations"] if d["language"] == "en")
        route = await propose_control_route(
            session,
            UUID(target["id"]),
            adapter_key="fixture",
            credential_ref="editorial/second",
            now=now,
        )
        control = await approve_control_route(
            session,
            editor,
            route.id,
            ControlApprovalInput(
                expected_route_token=route.route_token, scheduled_at=now, text="Контроль"
            ),
        )
        await enqueue_control_delivery(session, control.id, scheduled_at=now)

    response = await client.delete(
        f"{_CHANNELS}/{platform['id']}?version={platform['version']}", headers=csrf(client)
    )
    assert response.status_code == 204, response.text
    async with database_sessions() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.cancelled_at and status.attempt_id is None
        assert (await session.get_one(ControlApproval, control.id)).revoked_at
    publisher = PublicationFixturePublisher()
    check = ControlAdapterFixture()
    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler(
            {PUBLICATION_FIXTURE_KEY: publisher}, admit=admit_automatic_delivery
        ),
        CONTROL_DELIVERY_KIND: build_control_delivery_handler({"fixture": check}),
    }
    result = await run_batch(database_sessions, handlers, max_jobs=2)
    assert result.succeeded == 2
    assert not publisher.sent and not check.sent and not check.lookups
