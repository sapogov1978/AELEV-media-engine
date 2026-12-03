import asyncio
from collections import deque
from collections.abc import Set
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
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
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import (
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
    cancel_automatic_delivery,
    enqueue_automatic_delivery,
    enqueue_automatic_reconciliation,
    get_automatic_delivery_status,
)
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.worker import BatchResult, run_batch

pytestmark = pytest.mark.postgres
_PAUSE = "/api/v1/distribution/pause"


class _Publisher:
    def __init__(self, *, expire_lease: Sessions | None = None) -> None:
        self.expire_lease = expire_lease
        self.sent: list[AutomaticDeliveryRequest] = []
        self.checked: list[tuple[AutomaticDeliveryRequest, str | None]] = []
        self.observations = deque(["other_account", "absent", "published"])

    def permits_target(self, request: AutomaticDeliveryRequest) -> bool:
        return request.destination_url == "https://editorial.test/en"

    def supports_content(self, request: AutomaticDeliveryRequest) -> bool:
        return request.image is None

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        if self.expire_lease is not None:
            async with self.expire_lease.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.kind == AUTOMATIC_DELIVERY_KIND)
                    .values(lease_expires_at=utc_now() - timedelta(seconds=1))
                )
            self.expire_lease = None
        elif len(self.sent) == 1:
            raise OSError("Соединение с тестовой площадкой прервано")
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference="fixture:ordinary-post",
        )

    async def lookup(
        self,
        request: AutomaticDeliveryRequest,
        provider_reference: str | None,
    ) -> ControlObservation:
        self.checked.append((request, provider_reference))
        observed = self.observations.popleft()
        if observed == "absent":
            return ControlObservation(
                attempt_id=request.attempt_id,
                destination_url=request.destination_url,
                state="absent",
            )
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=(
                "https://different.test/en"
                if observed == "other_account"
                else request.destination_url
            ),
            state="published",
            provider_reference="fixture:ordinary-post",
        )


async def _prepare_intent(client: AsyncClient, sessions: Sessions) -> UUID:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Контрольная площадка", "editorial"))
    target = next(item for item in platform["destinations"] if item["language"] == "en")
    draft_id = await _new_draft(client, "Проверяем доставку поста.")
    await _approve_texts(client, sessions, draft_id)
    selected = await _choose(client, draft_id, 0, [platform["name"]])
    approval = await _confirm(client, draft_id, selected["preview_token"])
    now = utc_now() - timedelta(seconds=1)
    scheduled = await client.put(
        f"/api/v1/distribution/{draft_id}/schedule",
        json={"approval_id": approval["id"], "scheduled_at": now.isoformat()},
        headers=csrf(client),
    )
    assert scheduled.status_code == 200, scheduled.text
    async with sessions.begin() as session:
        route = await propose_control_route(
            session, UUID(target["id"]), adapter_key="fixture", credential_ref="ref:en", now=now
        )
        await session.flush()
        intent = AutomaticDeliveryIntent(
            id=uuid4(),
            draft_id=UUID(draft_id),
            approval_id=UUID(approval["id"]),
            destination_id=UUID(target["id"]),
            route_id=route.id,
            destination_url=target["url"],
            scheduled_at=now,
        )
        session.add(intent)
        await enqueue_automatic_delivery(session, intent.id, scheduled_at=now)
    return intent.id


async def _make_ready(sessions: Sessions) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(Job)
            .where(Job.kind == AUTOMATIC_DELIVERY_KIND)
            .values(available_at=utc_now() - timedelta(seconds=1))
        )


async def test_ordinary_delivery_requires_exact_absence_before_reusing_its_key(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    intent_id = await _prepare_intent(editorial_client, database_sessions)
    adapter = _Publisher()
    admitted: list[UUID] = []

    async def admit(
        _session: AsyncSession,
        intent: AutomaticDeliveryIntent,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission:
        assert "fixture" in automatic_adapter_keys
        assert intent.scheduled_at is not None and intent.scheduled_at <= now
        admitted.append(attempt_id)
        return AutomaticDeliveryAdmission(
            "fixture",
            AutomaticDeliveryRequest(
                attempt_id=attempt_id,
                route_id=intent.route_id,
                destination_id=intent.destination_id,
                destination_url=intent.destination_url,
                language=Language.EN,
                credential_ref="ref:en",
                title="Авторский пост",
                text="Точная согласованная редакция.",
            ),
        )

    async def step() -> BatchResult:
        await _make_ready(database_sessions)
        handler = build_automatic_delivery_handler({"fixture": adapter}, admit=admit)
        return await run_batch(database_sessions, {AUTOMATIC_DELIVERY_KIND: handler}, max_jobs=1)

    assert (await step()).failed == 1
    assert len(adapter.sent) == len(admitted) == 1
    attempt_id = adapter.sent[0].attempt_id
    await editorial_client.put(_PAUSE, headers=csrf(editorial_client), json={"paused": True})
    assert (await step()).failed == 1  # Ошибочная привязка результата.
    async with database_sessions() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.attempt_state == "unknown" and status.send_number == 1
    assert (await step()).failed == 1  # Подтверждённое отсутствие.
    for _ in range(9):
        assert (await step()).failed == 1
    assert len(adapter.sent) == len(admitted) == 1
    async with database_sessions() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.attempt_state == "absent" and status.job_state == JobState.QUEUED
    await editorial_client.put(_PAUSE, headers=csrf(editorial_client), json={"paused": False})
    assert (await step()).failed == 1  # POST ещё не подтверждает опубликованный результат.
    assert adapter.sent == [adapter.sent[0], adapter.sent[0]]
    assert admitted == [attempt_id, attempt_id]
    await editorial_client.put(_PAUSE, headers=csrf(editorial_client), json={"paused": True})
    assert (await step()).succeeded == 1
    async with database_sessions() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.attempt_id == attempt_id and status.attempt_state == "published"
        assert status.send_number == 2 and status.job_state == JobState.SUCCEEDED
        assert status.provider_reference == "fixture:ordinary-post"
        observations = await session.scalars(
            select(AutomaticDeliveryObservation).order_by(AutomaticDeliveryObservation.observed_at)
        )
        assert [(item.send_number, item.state) for item in observations] == [
            (1, "unknown"),
            (1, "absent"),
            (2, "accepted"),
            (2, "published"),
        ]


async def test_automatic_delivery_rejects_same_account_under_another_destination(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    first_id = await _prepare_intent(editorial_client, database_sessions)
    platform = await _register(editorial_client, _platform("Другая площадка", "editorial"))
    target = next(item for item in platform["destinations"] if item["language"] == "en")
    alias_id = uuid4()
    adapter = _Publisher()
    adapter.observations = deque(["published"])

    async def admit(
        _session: AsyncSession,
        intent: AutomaticDeliveryIntent,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission:
        assert "fixture" in automatic_adapter_keys
        assert intent.scheduled_at is not None and intent.scheduled_at <= now
        return AutomaticDeliveryAdmission(
            "fixture",
            AutomaticDeliveryRequest(
                attempt_id=attempt_id,
                route_id=intent.route_id,
                destination_id=intent.destination_id,
                destination_url=intent.destination_url,
                language=Language.EN,
                credential_ref="ref:en",
                title=None,
                text="Одна версия текста для одного аккаунта.",
            ),
        )

    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler({"fixture": adapter}, admit=admit)
    }
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).failed == 1
    async with database_sessions.begin() as session:
        original = await session.get_one(AutomaticDeliveryIntent, first_id)
        assert original.destination_id != UUID(target["id"])
        assert original.destination_url == target["url"]
        now = utc_now() - timedelta(seconds=1)
        route = await propose_control_route(
            session, UUID(target["id"]), adapter_key="fixture", credential_ref="ref:en", now=now
        )
        await session.flush()
        session.add(
            AutomaticDeliveryIntent(
                id=alias_id,
                draft_id=original.draft_id,
                approval_id=original.approval_id,
                destination_id=route.destination_id,
                route_id=route.id,
                destination_url=target["url"],
                scheduled_at=now,
            )
        )
        await enqueue_automatic_delivery(session, alias_id, scheduled_at=now)

    # Исход первой отправки ещё неизвестен. Другое назначение того же аккаунта блокируется.
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).failed == 1
    await _make_ready(database_sessions)
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).succeeded == 1
    assert len(adapter.sent) == len(adapter.checked) == 1
    async with database_sessions() as session:
        first = await get_automatic_delivery_status(session, first_id)
        assert first.attempt_state == "published" and first.send_number == 1
        alias = await get_automatic_delivery_status(session, alias_id)
        assert alias.attempt_id is None and alias.job_state is JobState.DEAD_LETTER
        audits = await session.scalars(
            select(SecurityAudit.action)
            .where(SecurityAudit.action.startswith("publication.automatic_"))
            .order_by(SecurityAudit.occurred_at)
        )
        assert list(audits) == [
            "publication.automatic_reserved",
            "publication.automatic_unknown",
            "publication.automatic_published",
        ]


async def test_expired_lease_preserves_one_send_for_operator_reconciliation(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    intent_id = await _prepare_intent(editorial_client, database_sessions)
    adapter = _Publisher(expire_lease=database_sessions)
    adapter.observations = deque(["published"])

    async def admit(
        _session: AsyncSession,
        intent: AutomaticDeliveryIntent,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission:
        assert "fixture" in automatic_adapter_keys
        assert intent.scheduled_at is not None and intent.scheduled_at <= now
        return AutomaticDeliveryAdmission(
            "fixture",
            AutomaticDeliveryRequest(
                attempt_id=attempt_id,
                route_id=intent.route_id,
                destination_id=intent.destination_id,
                destination_url=intent.destination_url,
                language=Language.EN,
                credential_ref="ref:en",
                title=None,
                text="Неизменяемая редакция поста.",
            ),
        )

    handlers = {
        AUTOMATIC_DELIVERY_KIND: build_automatic_delivery_handler({"fixture": adapter}, admit=admit)
    }
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).lost_lease == 1
    async with database_sessions.begin() as session:
        await session.execute(
            update(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND).values(max_attempts=1)
        )
        assert (await get_automatic_delivery_status(session, intent_id)).attempt_state == "reserved"
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).exhausted == 1

    async def recover() -> None:
        async with database_sessions.begin() as session:
            await enqueue_automatic_reconciliation(
                session, intent_id, adapter_keys=frozenset({"fixture"})
            )

    await asyncio.gather(recover(), recover())
    assert (await run_batch(database_sessions, handlers, max_jobs=1)).succeeded == 1
    assert len(adapter.sent) == len(adapter.checked) == 1
    assert adapter.checked[0] == (adapter.sent[0], None)
    async with database_sessions.begin() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.attempt_state == "published"
        assert (
            await session.scalar(
                select(func.count()).select_from(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND)
            )
            == 2
        )
        with pytest.raises(PublicationConflict, match="ожидающей сверки"):
            await enqueue_automatic_reconciliation(
                session, intent_id, adapter_keys=frozenset({"fixture"})
            )
        with pytest.raises(PublicationConflict, match="уже началась"):
            await cancel_automatic_delivery(session, intent_id)


async def test_cancelled_intent_never_reaches_admission_or_provider(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
) -> None:
    intent_id = await _prepare_intent(editorial_client, database_sessions)
    adapter = _Publisher()

    async def unexpected_admission(
        _session: AsyncSession,
        _intent: AutomaticDeliveryIntent,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission:
        pytest.fail("Отменённая отправка не должна получить допуск")

    async def cancel() -> None:
        async with database_sessions.begin() as session:
            await cancel_automatic_delivery(session, intent_id)

    await asyncio.gather(cancel(), cancel())
    handler = build_automatic_delivery_handler({"fixture": adapter}, admit=unexpected_admission)
    result = await run_batch(database_sessions, {AUTOMATIC_DELIVERY_KIND: handler}, max_jobs=1)
    assert result.succeeded == 1 and not adapter.sent and not adapter.checked
    async with database_sessions() as session:
        status = await get_automatic_delivery_status(session, intent_id)
        assert status.cancelled_at is not None and status.attempt_id is None
