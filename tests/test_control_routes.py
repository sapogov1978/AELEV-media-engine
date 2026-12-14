import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import Sessions, _platform, _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    ControlAttemptReservation,
    approve_control_route,
    propose_control_route,
    read_control_approval,
    read_control_route,
    record_control_observation,
    reserve_control_attempt,
    revoke_control_approval,
)
from aelev_media_engine.publication.control_transport import ControlObservation, ControlRejection
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.access import AuthorizationError, Principal
from aelev_media_engine.security.models import Role

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("reason", ["rate_limited", "temporary_failure"])
async def test_refused_control_post_requires_new_control(
    editorial_client: AsyncClient, database_sessions: Sessions, reason: ControlRejection
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(editorial_client, database_sessions)
    platform = await _register(editorial_client, _platform("Контроль", "stand"))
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
        reserved = await reserve_control_attempt(session, approval.id, now=now)
        await record_control_observation(
            session,
            approval.id,
            ControlObservation(
                attempt_id=reserved.request.attempt_id,
                destination_url=reserved.request.destination_url,
                state="absent",
                rejection=reason,
            ),
            now=now,
        )
        result = await read_control_approval(session, editor, route.id, approval.id)
        assert result.can_start_new_test
        assert (
            result.rejection_message
            and "подготовьте новый контрольный пост" in result.rejection_message
        )


@pytest.mark.parametrize(
    "deleted", [False, True], ids=["still-visible", "deleted-after-confirmation"]
)
async def test_control_route_activates_only_once_with_exact_confirmed_result(
    editorial_client: AsyncClient, database_sessions: Sessions, deleted: bool
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(editorial_client, database_sessions)
    platform = await _register(editorial_client, _platform("Контроль", "stand"))
    destination = platform["destinations"][0]
    now = utc_now()
    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            UUID(destination["id"]),
            adapter_key="stand",
            credential_ref="media/control/ru",
            now=now,
        )
    assert "credential_ref" not in route.model_dump()
    scheduled = now + timedelta(minutes=1)
    consent = ControlApprovalInput(
        expected_route_token=route.route_token,
        scheduled_at=scheduled,
        title="Контрольная публикация",
        text="Проверка конкретного аккаунта",
    )
    author = Principal(editor.actor_id, editor.login, None, frozenset({Role.OPERATOR}))
    async with database_sessions.begin() as session:
        with pytest.raises(AuthorizationError):
            await approve_control_route(session, author, route.id, consent)
        with pytest.raises(PublicationConflict, match="предпросмотра"):
            await approve_control_route(
                session,
                editor,
                route.id,
                consent.model_copy(update={"expected_route_token": "0" * 64}),
            )
        approval = await approve_control_route(session, editor, route.id, consent)
    async with database_sessions.begin() as session:
        repeated = await approve_control_route(session, editor, route.id, consent)
        assert repeated.id == approval.id
        with pytest.raises(PublicationConflict, match="существует"):
            await approve_control_route(
                session,
                editor,
                route.id,
                consent.model_copy(update={"text": "Другой пост"}),
            )
        with pytest.raises(PublicationConflict, match="ещё не наступило"):
            await reserve_control_attempt(session, approval.id, now=now)

    async def reserve() -> ControlAttemptReservation:
        async with database_sessions.begin() as session:
            return await reserve_control_attempt(session, approval.id, now=scheduled)

    results = await asyncio.gather(reserve(), reserve(), return_exceptions=True)
    attempt = next(item for item in results if isinstance(item, ControlAttemptReservation))
    assert sum(isinstance(item, PublicationConflict) for item in results) == 1
    assert attempt.request.destination_url == destination["url"]
    assert attempt.request.text == consent.text
    assert attempt.request.credential_ref == "media/control/ru"

    async with database_sessions.begin() as session:
        with pytest.raises(PublicationConflict, match="требует сверки"):
            await revoke_control_approval(session, editor, route.id, approval.id)
        with pytest.raises(PublicationConflict, match="другой"):
            await record_control_observation(
                session,
                approval.id,
                ControlObservation(
                    attempt_id=uuid4(),
                    destination_url=attempt.request.destination_url,
                    state="published",
                    provider_reference="proof",
                ),
                now=scheduled,
            )
        with pytest.raises(PublicationConflict, match="другой"):
            await record_control_observation(
                session,
                approval.id,
                ControlObservation(
                    attempt_id=attempt.request.attempt_id,
                    destination_url="https://another.test/en",
                    state="published",
                    provider_reference="proof",
                ),
                now=scheduled,
            )
        await record_control_observation(
            session,
            approval.id,
            ControlObservation(
                attempt_id=attempt.request.attempt_id,
                destination_url=attempt.request.destination_url,
                state="accepted",
                provider_reference="proof",
            ),
            now=scheduled,
        )
        assert (await read_control_route(session, editor, route.id)).qualified_at is None

    pause = await editorial_client.put(
        "/api/v1/distribution/pause", json={"paused": True}, headers=csrf(editorial_client)
    )
    assert pause.status_code == 200
    async with database_sessions.begin() as session:
        receipt = ControlObservation(
            attempt_id=attempt.request.attempt_id,
            destination_url=attempt.request.destination_url,
            state="published",
            provider_reference="proof",
        )
        published = await record_control_observation(session, approval.id, receipt, now=scheduled)
        assert published.state == "published"

    async with database_sessions.begin() as session:
        later = scheduled + timedelta(minutes=1)
        if deleted:
            missing = receipt.model_copy(update={"state": "absent"})
            with pytest.raises(PublicationConflict, match="уже зафиксирован"):
                await record_control_observation(session, approval.id, missing, now=later)
        else:
            await record_control_observation(session, approval.id, receipt, now=later)

    async with database_sessions() as session:
        current = await read_control_route(session, editor, route.id)
        assert current.current and current.qualified_at == scheduled
        assert (
            await read_control_approval(session, editor, route.id, approval.id)
        ).attempt_state == ("published")


async def test_rename_preserves_manually_proposed_route_until_platform_disabled(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(editorial_client, database_sessions)
    data = _platform("Контроль", "stand")
    platform = await _register(editorial_client, data)
    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            UUID(platform["destinations"][0]["id"]),
            adapter_key="stand",
            credential_ref="media/control/en",
            now=utc_now(),
        )

    for name, enabled in [("Новое название", True), ("Архив", False)]:
        response = await editorial_client.put(
            f"/api/v1/channels/{platform['id']}",
            json={
                **data,
                "name": name,
                "enabled": enabled,
                "expected_version": platform["version"],
            },
            headers=csrf(editorial_client),
        )
        assert response.status_code == 200, response.text
        platform = response.json()
        async with database_sessions() as session:
            current = await read_control_route(session, editor, route.id)
            assert current.current is enabled
            assert current.route_token == route.route_token


async def test_stale_route_cannot_activate_and_cancelled_approval_cannot_reserve(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(editorial_client, database_sessions)
    initial = _platform("Контроль", "stand")
    platform = await _register(editorial_client, initial)
    destination = platform["destinations"][0]
    now = utc_now()
    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            UUID(destination["id"]),
            adapter_key="stand",
            credential_ref="media/control/en",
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
        reserved = await reserve_control_attempt(session, approval.id, now=now)
    initial["destinations"][0]["url"] = "https://other.test/en"
    response = await editorial_client.put(
        f"/api/v1/channels/{platform['id']}",
        json={**initial, "expected_version": platform["version"]},
        headers=csrf(editorial_client),
    )
    assert response.status_code == 200
    async with database_sessions.begin() as session:
        observed = await record_control_observation(
            session,
            approval.id,
            ControlObservation(
                attempt_id=reserved.request.attempt_id,
                destination_url=reserved.request.destination_url,
                state="published",
                provider_reference="proof",
            ),
            now=now,
        )
        assert observed.state == "published"
        old = await read_control_route(session, editor, route.id)
        assert not old.current and old.qualified_at is None
        with pytest.raises(PublicationConflict, match="Адрес аккаунта изменился"):
            await propose_control_route(
                session,
                UUID(destination["id"]),
                adapter_key="stand",
                credential_ref="media/control/en",
                now=now,
                expected_destination_url=destination["url"],
            )
        updated = await propose_control_route(
            session,
            UUID(destination["id"]),
            adapter_key="stand",
            credential_ref="media/control/en",
            now=now,
            expected_destination_url=initial["destinations"][0]["url"],
        )
        assert updated.current and updated.id != route.id and updated.version == route.version + 1
        approval = await approve_control_route(
            session,
            editor,
            updated.id,
            ControlApprovalInput(
                expected_route_token=updated.route_token, scheduled_at=now, text="Проверка"
            ),
        )
        await revoke_control_approval(session, editor, updated.id, approval.id)
        with pytest.raises(PublicationConflict, match="недействительно"):
            await reserve_control_attempt(session, approval.id, now=now)
