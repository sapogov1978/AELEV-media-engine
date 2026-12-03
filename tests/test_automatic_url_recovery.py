import asyncio
from collections.abc import Set
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from test_automatic_worker import _prepare_intent, _Publisher
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _register,
)
from test_security_api import csrf

from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
    AutomaticDeliveryObservation,
)
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdmission,
    AutomaticDeliveryRequest,
)
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
    enqueue_automatic_delivery,
    enqueue_automatic_reconciliation,
    get_automatic_delivery_status,
)
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.models import Actor, SecurityAudit
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_ABSENT_URL = "https://editorial.test/@editor/100"
_WRONG_ACCOUNT_URL = "https://editorial.test/@another/101"
_CONFIRMED_URL = "https://editorial.test/@editor/102"
_PROVIDER_POST_ID = "102"
_ADAPTER_KEYS = frozenset({"fixture"})


class _EvidencePublisher(_Publisher):
    def __init__(self) -> None:
        super().__init__()
        self.hypotheses: list[tuple[AutomaticDeliveryRequest, str, datetime]] = []
        self.admitted: list[UUID] = []

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        raise OSError("Ответ площадки потерян")

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        self.hypotheses.append((request, publication_url, reserved_at))
        if publication_url == _ABSENT_URL:
            return ControlObservation(
                attempt_id=request.attempt_id,
                destination_url=request.destination_url,
                state="absent",
            )
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=(
                "https://editorial.test/another"
                if publication_url == _WRONG_ACCOUNT_URL
                else request.destination_url
            ),
            state="published",
            provider_reference=f"fixture:{request.attempt_id}:{_PROVIDER_POST_ID}",
            provider_post_id=_PROVIDER_POST_ID,
        )

    async def admit(
        self,
        _session: AsyncSession,
        intent: AutomaticDeliveryIntent,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission:
        assert "fixture" in automatic_adapter_keys
        assert intent.scheduled_at is not None and intent.scheduled_at <= now
        self.admitted.append(attempt_id)
        return AutomaticDeliveryAdmission(
            "fixture",
            AutomaticDeliveryRequest(
                attempt_id=attempt_id,
                route_id=intent.route_id,
                destination_id=intent.destination_id,
                destination_url=intent.destination_url,
                language=Language.EN,
                credential_ref="ref:en",
                title="Согласованный заголовок",
                text="Неизменяемый текст исходной попытки.",
            ),
        )


async def _submit(
    sessions: Sessions, intent_id: UUID, publication_url: str, actor_id: UUID
) -> None:
    async with sessions.begin() as session:
        await enqueue_automatic_reconciliation(
            session,
            intent_id,
            adapter_keys=_ADAPTER_KEYS,
            publication_url=publication_url,
            actor_id=actor_id,
            evidence_adapter_keys=_ADAPTER_KEYS,
        )


async def test_publication_url_checks_original_attempt_under_pause_without_resending(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    intent_id = await _prepare_intent(editorial_client, database_sessions)
    adapter = _EvidencePublisher()
    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler(
            {"fixture": adapter}, admit=adapter.admit
        )
    }
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).failed == 1
    attempt_id = adapter.sent[0].attempt_id
    async with database_sessions() as session:
        attempt = await session.get_one(AutomaticDeliveryAttempt, attempt_id)
        assert attempt.state == "unknown" and attempt.provider_reference is None
        reserved_at = attempt.reserved_at
        actor_id = await session.scalar(select(Actor.id).where(Actor.login == "owner"))
    assert actor_id is not None
    paused = await editorial_client.put(
        "/api/v1/distribution/pause", headers=csrf(editorial_client), json={"paused": True}
    )
    assert paused.status_code == 200

    async def submit(publication_url: str) -> None:
        await _submit(database_sessions, intent_id, publication_url, actor_id)

    for invalid_url in (_ABSENT_URL, _WRONG_ACCOUNT_URL):
        await submit(invalid_url)
        await run_batch(database_sessions, handlers, max_jobs=1)
        async with database_sessions() as session:
            pending = await get_automatic_delivery_status(session, intent_id)
            assert pending.attempt_id == attempt_id and pending.attempt_state == "unknown"
            assert pending.provider_reference is None and pending.send_number == 1
            observation_states = await session.scalars(
                select(AutomaticDeliveryObservation.state).where(
                    AutomaticDeliveryObservation.attempt_id == attempt_id
                )
            )
            assert list(observation_states) == ["unknown"]

    await asyncio.gather(submit(_CONFIRMED_URL), submit(_CONFIRMED_URL))
    with pytest.raises(PublicationConflict):
        await submit(_WRONG_ACCOUNT_URL)
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).succeeded == 1
    assert adapter.admitted == [attempt_id]
    assert len(adapter.sent) == 1 and not adapter.checked
    assert adapter.hypotheses == [
        (adapter.sent[0], url, reserved_at)
        for url in (_ABSENT_URL, _WRONG_ACCOUNT_URL, _CONFIRMED_URL)
    ]
    async with database_sessions() as session:
        result = await get_automatic_delivery_status(session, intent_id)
        assert result.attempt_id == attempt_id and result.attempt_state == "published"
        assert result.provider_reference == f"fixture:{attempt_id}:{_PROVIDER_POST_ID}"
        assert result.send_number == 1
        observations = await session.scalars(
            select(AutomaticDeliveryObservation)
            .where(AutomaticDeliveryObservation.attempt_id == attempt_id)
            .order_by(AutomaticDeliveryObservation.observed_at)
        )
        assert [(observation.send_number, observation.state) for observation in observations] == [
            (1, "unknown"),
            (1, "published"),
        ]
        submitters = await session.scalars(
            select(SecurityAudit.actor_id).where(
                SecurityAudit.subject_id == attempt_id,
                SecurityAudit.action == "publication.automatic_evidence_submitted",
            )
        )
        assert list(submitters) == [actor_id, actor_id, actor_id]
    with pytest.raises(PublicationConflict):
        await submit(_ABSENT_URL)


async def test_one_provider_post_cannot_confirm_two_drafts_on_the_same_account(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    first_intent_id = await _prepare_intent(editorial_client, database_sessions)
    platform = await _register(editorial_client, _platform("Другая площадка", "editorial"))
    target = next(item for item in platform["destinations"] if item["language"] == "en")
    draft_id = await _new_draft(editorial_client, "Второй пост с совпадающим итоговым текстом.")
    await _approve_texts(editorial_client, database_sessions, draft_id)
    selected = await _choose(editorial_client, draft_id, 0, [platform["name"]])
    approval = await _confirm(editorial_client, draft_id, selected["preview_token"])
    due_at = utc_now() - timedelta(seconds=1)
    schedule = await editorial_client.put(
        f"/api/v1/distribution/{draft_id}/schedule",
        json={"approval_id": approval["id"], "scheduled_at": due_at.isoformat()},
        headers=csrf(editorial_client),
    )
    assert schedule.status_code == 200, schedule.text
    second_intent_id = uuid4()
    async with database_sessions.begin() as session:
        first_intent = await session.get_one(AutomaticDeliveryIntent, first_intent_id)
        assert first_intent.draft_id != UUID(draft_id)
        assert first_intent.destination_id != UUID(target["id"])
        assert first_intent.destination_url == target["url"]
        route = await propose_control_route(
            session, UUID(target["id"]), adapter_key="fixture", credential_ref="ref:en", now=due_at
        )
        await session.flush()
        session.add(
            AutomaticDeliveryIntent(
                id=second_intent_id,
                draft_id=UUID(draft_id),
                approval_id=UUID(approval["id"]),
                destination_id=UUID(target["id"]),
                route_id=route.id,
                destination_url=target["url"],
                scheduled_at=due_at,
            )
        )
        await enqueue_automatic_delivery(session, second_intent_id, scheduled_at=due_at)
        actor_id = await session.scalar(select(Actor.id).where(Actor.login == "owner"))
    assert actor_id is not None

    adapter = _EvidencePublisher()
    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler(
            {"fixture": adapter}, admit=adapter.admit
        )
    }
    assert (await run_batch(database_sessions, handlers, max_jobs=2)).failed == 2
    assert len(adapter.sent) == 2 and adapter.sent[0].text == adapter.sent[1].text
    await _submit(database_sessions, first_intent_id, _CONFIRMED_URL, actor_id)
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).succeeded == 1
    await _submit(database_sessions, second_intent_id, _CONFIRMED_URL, actor_id)
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).failed == 1
    assert len(adapter.sent) == 2 and not adapter.checked
    assert [hypothesis[1] for hypothesis in adapter.hypotheses] == [_CONFIRMED_URL, _CONFIRMED_URL]
    async with database_sessions() as session:
        first = await get_automatic_delivery_status(session, first_intent_id)
        second = await get_automatic_delivery_status(session, second_intent_id)
        assert first.attempt_id != second.attempt_id
        assert first.attempt_state == "published" and first.send_number == 1
        assert first.provider_reference == f"fixture:{first.attempt_id}:{_PROVIDER_POST_ID}"
        assert second.attempt_state == "unknown" and second.send_number == 1
        assert second.provider_reference is None
        second_observations = await session.scalars(
            select(AutomaticDeliveryObservation.state).where(
                AutomaticDeliveryObservation.attempt_id == second.attempt_id
            )
        )
        assert list(second_observations) == ["unknown"]


async def test_upgrade_recovers_identity_from_existing_mastodon_receipt(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
) -> None:
    intent_id = await _prepare_intent(editorial_client, database_sessions)
    adapter = _EvidencePublisher()
    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler(
            {"fixture": adapter}, admit=adapter.admit
        )
    }
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).failed == 1
    attempt_id = adapter.sent[0].attempt_id
    reference = f"mastodon:v1:{attempt_id}:{_PROVIDER_POST_ID}"
    await asyncio.to_thread(
        run_cli, migrated_schema, "alembic", "downgrade", "0028_automatic_route_selection"
    )
    async with database_sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE publication_automatic_attempts "
                "SET state = 'published', adapter_key = 'mastodon', "
                "provider_reference = :reference "
                "WHERE id = :id"
            ),
            {"reference": reference, "id": attempt_id},
        )
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "upgrade", "head")
    async with database_sessions() as session:
        attempt = await session.get_one(AutomaticDeliveryAttempt, attempt_id)
        assert attempt.intent_id == intent_id and attempt.state == "published"
        assert attempt.provider_reference == reference
        assert attempt.provider_post_id == _PROVIDER_POST_ID
