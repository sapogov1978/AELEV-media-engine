import asyncio
import logging
from collections.abc import Mapping, Set
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import String, Uuid, any_, case, cast, column, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import LateralFromClause

from aelev_media_engine.editorial.models import Draft, DraftRevision, MaterialKind
from aelev_media_engine.editorial.review_models import EditorialReview
from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import Failure, utc_now
from aelev_media_engine.publication.automatic_models import (
    OCCUPIED_AUTOMATIC_STATES,
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_operator import ensure_automatic_intent
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    enqueue_automatic_delivery,
)
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.daily_slots import platform_slot_due
from aelev_media_engine.publication.development_queue import platform_archive_head
from aelev_media_engine.publication.freshness import effective_requeue, publication_deadline
from aelev_media_engine.publication.media_plan import book_day_slots
from aelev_media_engine.publication.models import (
    Destination,
    DevelopmentPlatformRelease,
    DevelopmentRelease,
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    Platform,
    PublicationApproval,
    PublicationSchedule,
    PublicationSelection,
)
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.sources.service import draft_source_removed
from aelev_media_engine.worker import JobHandler, run_batch

logger = logging.getLogger(__name__)


async def _wake_due_deferred_deliveries(session: AsyncSession, now: datetime, limit: int) -> None:
    # Используем текущее время выпуска вместо срока ожидания из прежнего расписания.
    has_started_attempt = (
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
            or_(
                AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
                AutomaticDeliveryAttempt.rejection.is_not(None),
            ),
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


async def _rebind_job_action(
    session: AsyncSession, intent_id: UUID
) -> Literal["enqueue", "reuse", "wait"]:
    active = (
        await session.execute(
            select(Job.id, Job.state)
            .where(
                Job.kind == AUTOMATIC_DELIVERY_KIND,
                Job.payload["intent_id"].as_string() == str(intent_id),
                Job.payload["publication_url"].as_string().is_(None),
                Job.state.in_((JobState.QUEUED, JobState.RUNNING)),
            )
            .limit(2)
        )
    ).all()
    if not active:
        return "enqueue"
    if len(active) != 1 or active[0].state is not JobState.QUEUED:
        return "wait"
    # Обработчик берёт блокировку задания перед черновиком. Пропускаем занятое задание.
    queued = await session.scalar(
        select(Job.id)
        .where(Job.id == active[0].id, Job.state == JobState.QUEUED)
        .with_for_update(skip_locked=True)
    )
    return "reuse" if queued is not None else "wait"


def _scheduled_targets() -> LateralFromClause:
    saved = func.jsonb_array_elements(PublicationApproval.targets).table_valued(
        column("value", JSONB)
    )
    platform, destination = aliased(Platform), aliased(Destination)
    # У новости один утверждённый комплект текстов для всей серии. Выводим назначения
    # из проверенных языковых версий, в том числе для площадок, добавленных позднее.
    development = (
        select(
            cast(
                func.jsonb_build_object(
                    "platform_id",
                    platform.id,
                    "platform_name",
                    platform.name,
                    "platform_version",
                    platform.version,
                    "destination_id",
                    destination.id,
                    "language",
                    destination.language,
                    "url",
                    destination.url,
                    "revision_id",
                    DraftRevision.id,
                    "report_id",
                    cast(literal(None), String),
                    "mode",
                    "automatic",
                ),
                JSONB,
            ).label("value")
        )
        .select_from(EditorialReview)
        .join(
            DraftRevision,
            (DraftRevision.draft_id == EditorialReview.draft_id)
            & EditorialReview.revision_ids.has_key(cast(DraftRevision.id, String)),
        )
        .join(destination, destination.language == DraftRevision.language)
        .join(platform, platform.id == destination.platform_id)
        .where(
            Draft.kind == MaterialKind.DEVELOPMENT,
            EditorialReview.id == PublicationApproval.review_id,
            EditorialReview.draft_id == Draft.id,
            destination.enabled,
            ~Draft.excluded_development_channels.contains(array([destination.id])),
            platform.enabled,
            destination.language
            == any_(func.coalesce(Draft.release_languages, Draft.working_languages)),
        )
        .correlate(Draft, PublicationApproval)
    )
    return (
        select(saved.c.value)
        .where(Draft.kind != MaterialKind.DEVELOPMENT)
        .correlate(Draft, PublicationApproval)
        .union_all(development)
        .lateral("scheduled_targets")
    )


async def enqueue_due_automatic_deliveries(
    session: AsyncSession,
    now: datetime,
    limit: int,
    *,
    adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    only_approval: UUID | None = None,
    ranked_external: bool = False,
) -> None:
    if only_approval is None:
        await _wake_due_deferred_deliveries(session, now, limit)
        await book_day_slots(session, now, adapter_keys, automatic_adapters)
    targets = _scheduled_targets()
    target = targets.c.value
    destination_key = target["destination_id"].as_string()
    destination_id = cast(destination_key, Uuid)
    selected_route = PublicationSelection.automatic_routes[destination_key].as_string()
    newer_route = aliased(ControlRoute)
    has_newer_route = (
        select(newer_route.id)
        .where(
            newer_route.destination_id == ControlRoute.destination_id,
            newer_route.version > ControlRoute.version,
        )
        .exists()
    )
    has_attempt = (
        select(AutomaticDeliveryAttempt.id)
        .where(AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id)
        .exists()
    )
    refused_by_same_adapter = (
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
            AutomaticDeliveryAttempt.state == "absent",
            AutomaticDeliveryAttempt.rejection != "invalid_post",
            AutomaticDeliveryAttempt.adapter_key == ControlRoute.adapter_key,
        )
        .exists()
    )
    returned_at = effective_requeue()
    has_delivery_for_window = (
        select(Job.id)
        .where(
            Job.kind == AUTOMATIC_DELIVERY_KIND,
            Job.payload["intent_id"].as_string() == cast(AutomaticDeliveryIntent.id, String),
            Job.payload["publication_url"].as_string().is_(None),
            or_(
                Job.created_at >= returned_at,
                Job.state.in_((JobState.QUEUED, JobState.RUNNING)),
            ),
        )
        .correlate(AutomaticDeliveryIntent, PublicationSchedule, ExternalPublicationPlan)
        .exists()
    )
    needs_requeue = returned_at.is_not(None) & ~has_delivery_for_window
    statement = (
        select(
            PublicationSchedule.draft_id,
            PublicationApproval.id,
            target,
            Draft.kind,
            ControlRoute.id,
            ControlRoute.version,
            AutomaticDeliveryIntent.id,
            case((needs_requeue, returned_at)).label("requeue_time"),
        )
        .select_from(PublicationSchedule)
        .join(
            PublicationApproval,
            (PublicationApproval.id == PublicationSchedule.approval_id)
            & (PublicationApproval.draft_id == PublicationSchedule.draft_id),
        )
        .join(Draft, Draft.id == PublicationSchedule.draft_id)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
        .outerjoin(PublicationSelection, PublicationSelection.draft_id == Draft.id)
        .join(targets, true())
        .join(Destination, Destination.id == destination_id)
        .join(ControlRoute, ControlRoute.destination_id == Destination.id)
        .join(Platform, Platform.id == Destination.platform_id)
        .outerjoin(
            AutomaticDeliveryIntent,
            (AutomaticDeliveryIntent.approval_id == PublicationApproval.id)
            & (AutomaticDeliveryIntent.destination_id == Destination.id),
        )
        .where(
            target["mode"].as_string() == "automatic",
            target["revision_id"].as_string().is_not(None),
            Draft.version == PublicationApproval.draft_version,
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            ~draft_source_removed(),
            func.coalesce(PublicationSelection.version, 0) == PublicationApproval.selection_version,
            Platform.id == cast(target["platform_id"].as_string(), Uuid),
            Platform.enabled,
            Destination.enabled,
            or_(
                Draft.kind != MaterialKind.DEVELOPMENT,
                ~select(ManualDeliveryAttempt.id)
                .where(
                    ManualDeliveryAttempt.draft_id == Draft.id,
                    ManualDeliveryAttempt.destination_url == Destination.url,
                    ManualDeliveryAttempt.state.in_(("started", "published")),
                )
                .exists(),
            ),
            ~select(AutomaticDeliveryAttempt.id)
            .where(
                AutomaticDeliveryAttempt.draft_id == Draft.id,
                AutomaticDeliveryAttempt.destination_url == Destination.url,
                AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
            )
            .exists(),
            or_(
                Draft.kind != MaterialKind.DEVELOPMENT,
                ~select(DevelopmentRelease.draft_id)
                .where(DevelopmentRelease.draft_id == Draft.id)
                .exists(),
                select(DevelopmentPlatformRelease.draft_id)
                .where(
                    DevelopmentPlatformRelease.draft_id == Draft.id,
                    DevelopmentPlatformRelease.platform_id == Platform.id,
                )
                .exists(),
                Draft.source_revision_id == platform_archive_head(Platform.id),
            ),
            ControlRoute.qualified_at.is_not(None),
            ControlRoute.adapter_key.in_(adapter_keys),
            ~has_newer_route,
            ControlRoute.platform_version == Platform.version,
            or_(
                target["route_id"].as_string().is_(None),
                cast(Platform.version, String) == target["platform_version"].as_string(),
                cast(Platform.destination_version, String)
                == func.coalesce(
                    target["destination_version"].as_string(),
                    target["platform_version"].as_string(),
                ),
            ),
            or_(
                Draft.kind == MaterialKind.DEVELOPMENT,
                selected_route.is_(None),
                selected_route == cast(ControlRoute.id, String),
            ),
            ControlRoute.destination_url == Destination.url,
            ControlRoute.destination_url == target["url"].as_string(),
            ControlRoute.language == Destination.language,
            ControlRoute.language == target["language"].as_string(),
            or_(
                PublicationSchedule.scheduled_at <= now,
                PublicationSchedule.scheduled_at.is_(None),
            ),
            or_(Draft.kind == MaterialKind.OWN, Draft.published_at.is_not(None)),
            or_(
                Draft.kind == MaterialKind.OWN,
                ExternalPublicationPlan.urgent,
                platform_slot_due(Draft.id, Platform.id, now),
                select(DevelopmentPlatformRelease.draft_id)
                .where(
                    DevelopmentPlatformRelease.draft_id == Draft.id,
                    DevelopmentPlatformRelease.platform_id == Platform.id,
                )
                .exists(),
            ),
            or_(Draft.kind != MaterialKind.EXTERNAL, Draft.material_language.is_not(None)),
            or_(Draft.kind != MaterialKind.EXTERNAL, publication_deadline(ranked=True) > now),
            or_(
                Draft.kind != MaterialKind.EXTERNAL,
                ExternalRelease.draft_id.is_not(None),
                ExternalPublicationPlan.draft_id.is_(None) & (not ranked_external),
                (ExternalPublicationPlan.slot_at <= now)
                & (ExternalPublicationPlan.slot_until > now),
            ),
            or_(
                AutomaticDeliveryIntent.id.is_(None),
                AutomaticDeliveryIntent.cancelled_at.is_(None)
                & (
                    (needs_requeue & ~has_attempt)
                    | (
                        (AutomaticDeliveryIntent.route_id != ControlRoute.id)
                        & (~has_attempt | refused_by_same_adapter)
                    )
                ),
            ),
        )
        .order_by(
            case(
                (Draft.kind == MaterialKind.DEVELOPMENT, 0),
                (Draft.kind == MaterialKind.OWN, 1),
                else_=2,
            ),
            ExternalPublicationPlan.slot_at.asc().nulls_last(),
            Draft.published_at.asc().nulls_last(),
            PublicationSchedule.scheduled_at.asc().nulls_last(),
            PublicationSchedule.draft_id,
            destination_id,
        )
        .limit(limit)
        .with_for_update(of=Draft, skip_locked=only_approval is None)
    )
    if only_approval is not None:
        statement = statement.where(PublicationSchedule.approval_id == only_approval)
    rows = await session.execute(statement)
    prepared: set[UUID] = set()
    for (
        draft_id,
        approval_id,
        values,
        kind,
        route_id,
        route_version,
        prior_intent_id,
        requeue_time,
    ) in rows:
        current = await session.get(PublicationSchedule, draft_id, populate_existing=True)
        if current is None or current.approval_id != approval_id:
            continue
        if current.scheduled_at is not None and current.scheduled_at > now:
            continue
        job_action = (
            "enqueue"
            if prior_intent_id is None
            else await _rebind_job_action(session, prior_intent_id)
        )
        if job_action == "wait":
            continue
        resolved = Target.model_validate(
            {**values, "route_id": route_id, "route_version": route_version}
        )
        if draft_id not in prepared:
            from aelev_media_engine.publication.variants import prepare_review_variants

            approval = await session.get_one(PublicationApproval, approval_id)
            await prepare_review_variants(session, draft_id, approval.review_id)
            prepared.add(draft_id)
        intent = await ensure_automatic_intent(
            session, current, resolved, development=kind is MaterialKind.DEVELOPMENT
        )
        if job_action == "enqueue" and intent.cancelled_at is None and intent.route_id == route_id:
            await enqueue_automatic_delivery(
                session,
                intent.id,
                scheduled_at=current.scheduled_at or now,
                route_id=route_id if prior_intent_id is not None else None,
                requeued_at=requeue_time if prior_intent_id is not None else None,
            )


async def dispatch_publication_now(
    sessions: async_sessionmaker[AsyncSession],
    approval_id: UUID,
    *,
    handler: JobHandler,
    adapter_keys: Set[str],
) -> None:
    try:
        async with asyncio.timeout(20), sessions.begin() as session:
            await enqueue_due_automatic_deliveries(
                session, utc_now(), 20, adapter_keys=adapter_keys, only_approval=approval_id
            )
            job_ids = list(
                await session.scalars(
                    select(Job.id)
                    .join(
                        AutomaticDeliveryIntent,
                        Job.payload["intent_id"].as_string()
                        == cast(AutomaticDeliveryIntent.id, String),
                    )
                    .where(
                        AutomaticDeliveryIntent.approval_id == approval_id,
                        Job.kind == AUTOMATIC_DELIVERY_KIND,
                        Job.state == JobState.QUEUED,
                        Job.payload["publication_url"].as_string().is_(None),
                    )
                    .order_by(Job.available_at, Job.id)
                    .limit(20)
                )
            )
        if job_ids:
            await run_batch(
                sessions,
                {AUTOMATIC_DELIVERY_KIND: handler},
                clock=utc_now,
                max_jobs=len(job_ids),
                max_seconds=30,
                job_ids=job_ids,
            )
    except (SQLAlchemyError, TimeoutError):
        logger.warning("Немедленный выпуск %s ожидает планового запуска", approval_id)
