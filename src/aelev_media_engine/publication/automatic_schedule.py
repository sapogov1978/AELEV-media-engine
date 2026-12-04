from collections.abc import Set
from datetime import datetime

from sqlalchemy import String, Uuid, case, cast, column, func, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import Failure
from aelev_media_engine.publication.automatic_models import (
    OCCUPIED_AUTOMATIC_STATES,
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_operator import ensure_automatic_intent
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    enqueue_automatic_delivery,
)
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.models import SecurityAudit


async def _wake_due_deferred_deliveries(session: AsyncSession, now: datetime, limit: int) -> None:
    # Используем текущее время выпуска вместо срока ожидания из прежнего расписания.
    has_started_attempt = (
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
            AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
        )
        .exists()
    )
    rescheduled = (
        select(SecurityAudit.id)
        .where(
            SecurityAudit.subject_id == AutomaticDeliveryIntent.draft_id,
            SecurityAudit.action == "publication.scheduled",
            SecurityAudit.occurred_at > JobAttempt.started_at,
        )
        .exists()
    )
    jobs = await session.scalars(
        select(Job)
        .join(
            AutomaticDeliveryIntent,
            Job.payload["intent_id"].as_string() == cast(AutomaticDeliveryIntent.id, String),
        )
        .join(PublicationSchedule, PublicationSchedule.draft_id == AutomaticDeliveryIntent.draft_id)
        .join(JobAttempt, (JobAttempt.job_id == Job.id) & (JobAttempt.number == Job.attempts))
        .where(
            Job.kind == AUTOMATIC_DELIVERY_KIND,
            Job.state == JobState.QUEUED,
            Job.available_at > now,
            Job.payload["publication_url"].as_string().is_(None),
            JobAttempt.error_code == Failure.DEFERRED,
            AutomaticDeliveryIntent.cancelled_at.is_(None),
            PublicationSchedule.approval_id == AutomaticDeliveryIntent.approval_id,
            PublicationSchedule.scheduled_at <= now,
            ~has_started_attempt,
            rescheduled,
        )
        .order_by(PublicationSchedule.scheduled_at, Job.id)
        .limit(limit)
        .with_for_update(of=Job, skip_locked=True)
    )
    for job in jobs:
        job.available_at = now
        job.updated_at = now


async def enqueue_due_automatic_deliveries(
    session: AsyncSession, now: datetime, limit: int, *, adapter_keys: Set[str]
) -> None:
    await _wake_due_deferred_deliveries(session, now, limit)
    targets = (
        func.jsonb_array_elements(PublicationApproval.targets)
        .table_valued(column("value", JSONB))
        .lateral("scheduled_targets")
    )
    target = targets.c.value
    destination_id = cast(target["destination_id"].as_string(), Uuid)
    route_id = cast(target["route_id"].as_string(), Uuid)
    has_intent = (
        select(AutomaticDeliveryIntent.id)
        .where(
            AutomaticDeliveryIntent.approval_id == PublicationSchedule.approval_id,
            AutomaticDeliveryIntent.destination_id == destination_id,
        )
        .exists()
    )
    rows = await session.execute(
        select(PublicationSchedule, target)
        .join(PublicationApproval, PublicationApproval.id == PublicationSchedule.approval_id)
        .join(Draft, Draft.id == PublicationSchedule.draft_id)
        .join(targets, true())
        .join(ControlRoute, ControlRoute.id == route_id)
        .where(
            target["mode"].as_string() == "automatic",
            ControlRoute.destination_id == destination_id,
            ControlRoute.qualified_at.is_not(None),
            ControlRoute.adapter_key.in_(adapter_keys),
            or_(
                PublicationSchedule.scheduled_at <= now,
                PublicationSchedule.scheduled_at.is_(None),
            ),
            ~has_intent,
        )
        .order_by(
            case(
                (Draft.kind == MaterialKind.DEVELOPMENT, 0),
                (Draft.kind == MaterialKind.OWN, 1),
                else_=2,
            ),
            Draft.published_at.asc().nulls_last(),
            PublicationSchedule.scheduled_at.asc().nulls_last(),
            PublicationSchedule.draft_id,
            destination_id,
        )
        .limit(limit)
        .with_for_update(of=Draft, skip_locked=True)
    )
    for schedule, values in rows:
        approval_id = schedule.approval_id
        current = await session.get(PublicationSchedule, schedule.draft_id, populate_existing=True)
        if current is None or current.approval_id != approval_id:
            continue
        if current.scheduled_at is not None and current.scheduled_at > now:
            continue
        intent = await ensure_automatic_intent(session, current, Target.model_validate(values))
        if intent.cancelled_at is None:
            await enqueue_automatic_delivery(
                session, intent.id, scheduled_at=current.scheduled_at or now
            )
