from collections.abc import Set
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    Sessions,
    _approve_texts,
    _choose,
    _legacy_manual_approval,
    _new_draft,
    _platform,
    _register,
)
from test_publication_targets import (
    publication_client as publication_client,
)
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import approve, get_preview, set_selection
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    propose_control_route,
    record_control_observation,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.media_plan import book_day_slots
from aelev_media_engine.publication.models import (
    ManualDeliveryAttempt,
    PublicationApproval,
    PublicationDaySlot,
    PublicationSelection,
)
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import ApprovalView, SelectionInput
from aelev_media_engine.security.models import Actor
from aelev_media_engine.worker import DeferJob

pytestmark = pytest.mark.postgres
_ADAPTER_KEYS = frozenset({PUBLICATION_FIXTURE_KEY})


async def test_automatic_admission_keeps_manual_approval_and_binds_exact_current_route(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционный стенд", "publication-stand"))
    alias_platform = await _register(client, _platform("Второе имя площадки", "publication-stand"))
    destinations = {target["language"]: target for target in platform["destinations"]}
    aliases = {target["language"]: target for target in alias_platform["destinations"]}
    english, russian = destinations["en"], destinations["ru"]
    english_id, russian_id = UUID(english["id"]), UUID(russian["id"])
    draft_id = UUID(await _new_draft(client, "Заметка автора о результате исследования"))
    unselected_draft_id = UUID(await _new_draft(client, "Заметка без выбранной площадки"))
    await _approve_texts(client, database_sessions, str(draft_id))
    manual_preview = await _choose(client, str(draft_id), 0, [platform["name"]])
    manual_approval = await _legacy_manual_approval(client, database_sessions, manual_preview)
    assert manual_preview["blocker"] == "automatic_route_unavailable"
    distribution = f"/api/v1/distribution/{draft_id}"
    schedule = f"{distribution}/schedule"
    now = utc_now()

    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            english_id,
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref=f"fixture:{english_id}",
            now=now,
        )
        ignored = await get_preview(session, editor, draft_id, automatic_adapter_keys=_ADAPTER_KEYS)
        assert not ignored.available_automatic_routes
        control = await approve_control_route(
            session,
            editor,
            route.id,
            ControlApprovalInput(
                expected_route_token=route.route_token, scheduled_at=now, text="Проверка аккаунта"
            ),
        )
        control_attempt = await reserve_control_attempt(session, control.id, now=now)
        observation = ControlObservation(
            attempt_id=control_attempt.request.attempt_id,
            destination_url=english["url"],
            state="accepted",
        )
        await record_control_observation(session, control.id, observation, now=now)
        ignored = await get_preview(session, editor, draft_id, automatic_adapter_keys=_ADAPTER_KEYS)
        assert not ignored.available_automatic_routes
        await record_control_observation(
            session,
            control.id,
            ControlObservation(
                attempt_id=observation.attempt_id,
                destination_url=observation.destination_url,
                state="published",
                provider_reference="confirmed-control-post",
            ),
            now=now,
        )
    async with database_sessions.begin() as session:
        preview = await get_preview(session, editor, draft_id, automatic_adapter_keys=_ADAPTER_KEYS)
        assert preview.approval is not None and not preview.approval.current
        assert preview.approval.id == manual_approval.id
        [option] = preview.available_automatic_routes
        assert option.route_id == route.id and option.destination_id == english_id
        assert option.destination_url == english["url"] and option.language == "en"
        stored = await session.get_one(PublicationApproval, manual_approval.id)
        assert stored.targets == manual_approval.targets
        before_selection = await get_preview(
            session, editor, unselected_draft_id, automatic_adapter_keys=_ADAPTER_KEYS
        )
        assert not before_selection.selected_platform_names
        assert before_selection.available_automatic_routes == [option]

    duplicate_selection = await client.put(
        f"/api/v1/approvals/{draft_id}/destinations",
        headers=csrf(client),
        json={"expected_version": 1, "platform_names": [platform["name"], alias_platform["name"]]},
    )
    assert duplicate_selection.status_code == 409, duplicate_selection.text
    async with database_sessions() as session:
        legacy = await session.get_one(PublicationSelection, draft_id)
        legacy.platform_ids = [*legacy.platform_ids, UUID(alias_platform["id"])]
        await session.flush()
        duplicate_preview = await get_preview(session, editor, draft_id)
        assert duplicate_preview.blocker == "duplicate_destinations"
        assert duplicate_preview.approval is not None and not duplicate_preview.approval.current
        with pytest.raises(PublicationConflict, match="только на одной площадке"):
            await approve(
                session, editor, draft_id, expected_preview_token=duplicate_preview.preview_token
            )
        await session.rollback()

    def selection(destination_id: UUID) -> SelectionInput:
        return SelectionInput(
            expected_version=1,
            platform_names=frozenset({platform["name"]}),
            automatic_routes={destination_id: route.id},
        )

    async with database_sessions.begin() as session:
        with pytest.raises(PublicationConflict, match="предпросмотра"):
            await set_selection(
                session,
                editor,
                draft_id,
                selection(russian_id),
                automatic_adapter_keys=_ADAPTER_KEYS,
            )
        with pytest.raises(PublicationConflict, match="предпросмотра"):
            await set_selection(session, editor, draft_id, selection(english_id))
        chosen = await set_selection(
            session, editor, draft_id, selection(english_id), automatic_adapter_keys=_ADAPTER_KEYS
        )
        assert chosen.selection_version == 2
        assert chosen.approval is not None and not chosen.approval.current
        with pytest.raises(PublicationConflict, match="изменились"):
            await approve(session, editor, draft_id, expected_preview_token=chosen.preview_token)
        approval = await approve(
            session,
            editor,
            draft_id,
            expected_preview_token=chosen.preview_token,
            automatic_adapter_keys=_ADAPTER_KEYS,
        )
        assert isinstance(approval, ApprovalView)
        assert {target.language: target.mode for target in approval.targets} == {
            "en": "automatic",
        }

    scheduled = await client.put(
        schedule,
        headers=csrf(client),
        json={"approval_id": str(approval.id), "scheduled_at": now.isoformat()},
    )
    assert scheduled.status_code == 200, scheduled.text
    intent = AutomaticDeliveryIntent(
        id=uuid4(),
        draft_id=draft_id,
        approval_id=approval.id,
        destination_id=english_id,
        route_id=route.id,
        destination_url=english["url"],
        scheduled_at=now,
    )
    attempt_id = uuid4()

    async def admit(
        requested: AutomaticDeliveryIntent = intent, *, keys: Set[str] = _ADAPTER_KEYS
    ) -> None:
        async with database_sessions.begin() as session:
            allowed = await admit_automatic_delivery(
                session, requested, attempt_id=attempt_id, now=now, automatic_adapter_keys=keys
            )
            assert allowed.adapter_key == PUBLICATION_FIXTURE_KEY
            assert allowed.request.attempt_id == attempt_id
            assert allowed.request.route_id == route.id
            assert allowed.request.destination_id == english_id
            assert allowed.request.destination_url == english["url"]
            assert allowed.request.credential_ref == f"fixture:{english_id}"
            assert allowed.request.title == "Headline en"
            assert allowed.request.text == "Editorial text en"

    await admit()
    moved_time = now + timedelta(minutes=30)
    moved = await client.put(
        schedule,
        headers=csrf(client),
        json={"approval_id": str(approval.id), "scheduled_at": moved_time.isoformat()},
    )
    assert moved.status_code == 200, moved.text
    with pytest.raises(DeferJob) as moved_admission:
        await admit()
    assert moved_admission.value.retry_at == moved_time
    moved = await client.put(
        schedule,
        headers=csrf(client),
        json={
            "approval_id": str(approval.id),
            "scheduled_at": (now - timedelta(minutes=10)).isoformat(),
        },
    )
    assert moved.status_code == 200, moved.text
    await admit()
    with pytest.raises(DeferJob):
        await admit(keys=frozenset())
    intent.destination_url = russian["url"]
    with pytest.raises(PublicationConflict, match="назначением"):
        await admit()
    intent.destination_url = english["url"]
    intent.route_id = uuid4()
    with pytest.raises(PublicationConflict, match="назначением"):
        await admit()
    intent.route_id = route.id
    english_url_hash = sha256(english["url"].encode()).digest()
    async with database_sessions() as session:
        session.add(
            ManualDeliveryAttempt(
                id=uuid4(),
                draft_id=draft_id,
                approval_id=manual_approval.id,
                destination_id=UUID(aliases["en"]["id"]),
                destination_url=english["url"],
                destination_url_digest=english_url_hash,
                state="published",
                started_by=editor.actor_id,
                started_at=now,
                publication_url="https://publication-stand.test/already-published",
            )
        )
        await session.flush()
        with pytest.raises(PublicationConflict, match="ручной выпуск"):
            await admit_automatic_delivery(
                session,
                intent,
                attempt_id=attempt_id,
                now=now,
                automatic_adapter_keys=_ADAPTER_KEYS,
            )
        await session.rollback()

    pause_url = "/api/v1/distribution/pause"
    assert (
        await client.put(pause_url, headers=csrf(client), json={"paused": True})
    ).status_code == 200
    with pytest.raises(DeferJob):
        await admit()
    assert (
        await client.put(pause_url, headers=csrf(client), json={"paused": False})
    ).status_code == 200

    original_url = "https://t.me/testmarket/42"
    external = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Редакционный комментарий.",
            "url": original_url,
            "published_at": now.isoformat(),
        },
    )
    assert external.status_code == 201, external.text
    external_id = UUID(external.json()["id"])
    await _approve_texts(client, database_sessions, str(external_id))
    async with database_sessions.begin() as session:
        chosen = await set_selection(
            session,
            editor,
            external_id,
            selection(english_id).model_copy(update={"expected_version": 0}),
            automatic_adapter_keys=_ADAPTER_KEYS,
        )
        external_approval = await approve(
            session,
            editor,
            external_id,
            expected_preview_token=chosen.preview_token,
            automatic_adapter_keys=_ADAPTER_KEYS,
        )
        assert isinstance(external_approval, ApprovalView)
    scheduled = await client.put(
        f"/api/v1/distribution/{external_id}/schedule",
        headers=csrf(client),
        json={"approval_id": str(external_approval.id)},
    )
    assert scheduled.status_code == 200, scheduled.text
    external_intent = AutomaticDeliveryIntent(
        id=uuid4(),
        draft_id=external_id,
        approval_id=external_approval.id,
        destination_id=english_id,
        route_id=route.id,
        destination_url=english["url"],
    )
    async with database_sessions.begin() as session:
        morning = (now + timedelta(days=1)).replace(hour=5, minute=0, second=0, microsecond=0)
        await book_day_slots(session, morning, _ADAPTER_KEYS, None)
        slot = await session.get_one(
            PublicationDaySlot, (UUID(platform["id"]), morning.date(), external_id)
        )
        with pytest.raises(DeferJob):
            await admit_automatic_delivery(
                session,
                external_intent,
                attempt_id=uuid4(),
                now=morning,
                automatic_adapter_keys=_ADAPTER_KEYS,
            )
        now = slot.slot_at
    async with database_sessions.begin() as session:
        allowed = await admit_automatic_delivery(
            session,
            external_intent,
            attempt_id=uuid4(),
            now=now,
            automatic_adapter_keys=_ADAPTER_KEYS,
        )
        assert allowed.request.source_url == original_url
        assert allowed.request.source_attribution == "link"
        external_draft = await session.get_one(Draft, external_id)
        external_draft.source_url = "https://t.me/testmarket/43"
    with pytest.raises(PublicationConflict, match="действующего согласования"):
        await admit(external_intent)

    async with database_sessions.begin() as session:
        actor = await session.get_one(Actor, editor.actor_id)
        actor.enabled = False
    with pytest.raises(PublicationConflict, match="отозван"):
        await admit()
    async with database_sessions.begin() as session:
        actor = await session.get_one(Actor, editor.actor_id)
        actor.enabled = True
        await propose_control_route(
            session,
            english_id,
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref="publication/en/v2",
            now=now,
        )
    with pytest.raises(PublicationConflict, match="маршрут изменился"):
        await admit()
