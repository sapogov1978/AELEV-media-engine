from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.analytics.collection import InvalidMetricObservation, collect_snapshot
from aelev_media_engine.analytics.contracts import MetricsProvider
from aelev_media_engine.analytics.history import PublicationNotVerified
from aelev_media_engine.analytics.models import MetricSnapshot
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, as_utc, enqueue
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryObservation,
)
from aelev_media_engine.worker import Handler, InvalidJobPayload, PreparedHandler

METRICS_COLLECTION_KIND = "analytics.collect_metrics"


async def enqueue_due_metrics(
    session: AsyncSession,
    now: datetime,
    limit: int,
    *,
    providers: Mapping[str, MetricsProvider],
) -> None:
    now = as_utc(now)
    period_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = period_start.date().isoformat()
    confirmed = (
        select(AutomaticDeliveryObservation.id)
        .where(
            AutomaticDeliveryObservation.attempt_id == AutomaticDeliveryAttempt.id,
            AutomaticDeliveryObservation.send_number == AutomaticDeliveryAttempt.send_number,
            AutomaticDeliveryObservation.state == "published",
            AutomaticDeliveryObservation.provider_reference
            == AutomaticDeliveryAttempt.provider_reference,
        )
        .exists()
    )
    last = (
        select(func.max(MetricSnapshot.collected_at))
        .where(MetricSnapshot.attempt_id == AutomaticDeliveryAttempt.id)
        .correlate(AutomaticDeliveryAttempt)
        .scalar_subquery()
    )
    attempt_key = cast(AutomaticDeliveryAttempt.id, String)
    active_or_collected_today = (
        select(Job.id)
        .where(
            Job.kind == METRICS_COLLECTION_KIND,
            Job.payload["attempt_id"].as_string() == attempt_key,
            or_(
                Job.state.in_((JobState.QUEUED, JobState.RUNNING)),
                Job.idempotency_key == attempt_key + ":" + day,
            ),
        )
        .exists()
    )
    due = await session.scalars(
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.state == "published",
            confirmed,
            ~active_or_collected_today,
            or_(
                last.is_(None),
                (last < period_start) & AutomaticDeliveryAttempt.adapter_key.in_(providers),
            ),
        )
        .order_by(last.asc().nulls_first(), AutomaticDeliveryAttempt.id)
        .limit(limit)
    )
    for attempt_id in due:
        await enqueue(
            session,
            kind=METRICS_COLLECTION_KIND,
            idempotency_key=f"{attempt_id}:{day}",
            payload={"attempt_id": str(attempt_id)},
            now=now,
        )


async def _done(_session: AsyncSession, _lease: Lease) -> None:
    return None


def build_metrics_handler(providers: Mapping[str, MetricsProvider]) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        payload = lease.payload.get("attempt_id")
        if set(lease.payload) != {"attempt_id"} or not isinstance(payload, str):
            raise InvalidJobPayload("Укажите идентификатор попытки выпуска")
        try:
            attempt_id = UUID(payload)
            await collect_snapshot(sessions, attempt_id, lease.job_id, providers, lease=lease)
        except (InvalidMetricObservation, PublicationNotVerified, ValueError) as error:
            raise InvalidJobPayload("Не удалось подтвердить происхождение снимка") from error
        return _done

    return PreparedHandler(prepare)
