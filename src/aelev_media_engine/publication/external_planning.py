from __future__ import annotations

from collections.abc import Set
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Interval, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.editorial.external_ranking import enqueue_external_ranking
from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.review_models import EditorialReview, ReviewDecision, ReviewStage
from aelev_media_engine.editorial.service import (
    _current_revision,
    current_revisions,
    external_expires_at,
)
from aelev_media_engine.editorial.translation_jobs import enqueue_translations
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.daily_slots import PUBLICATION_PLAN_LOCK, day_window
from aelev_media_engine.publication.external_quota import (
    _control,
    _quota,
    editorial_day_bounds,
)
from aelev_media_engine.publication.freshness import publication_deadline
from aelev_media_engine.publication.models import (
    Destination,
    ExternalPublicationPlan,
    ExternalRelease,
    Platform,
    PublicationSchedule,
    PublicationSelection,
)
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred


def clear_slot(plan: ExternalPublicationPlan) -> None:
    plan.slot_at = None
    plan.slot_until = None
    plan.urgent = False


async def queue_external(
    session: AsyncSession,
    draft: Draft,
    original: EditorialReview,
    now: datetime,
    *,
    requeued_at: datetime | None = None,
) -> ExternalPublicationPlan | None:
    if await session.get(ExternalRelease, draft.id) is not None:
        return None
    plan = await session.get(
        ExternalPublicationPlan, draft.id, with_for_update=True, populate_existing=True
    )
    if plan is not None and plan.original_review_id == original.id:
        return plan
    if plan is None:
        plan = ExternalPublicationPlan(
            draft_id=draft.id,
            original_review_id=original.id,
            queued_at=requeued_at or now,
            requeued_at=requeued_at,
        )
        session.add(plan)
    else:
        plan.original_review_id = original.id
        plan.queued_at = now
        plan.score = None
        plan.ranking = None
        clear_slot(plan)
    await session.flush()
    selection = await session.get(PublicationSelection, draft.id)
    if selection is not None and selection.platform_ids:
        await enqueue_external_ranking(session, plan, now)
    return plan


async def _ready_route(session: AsyncSession, draft: Draft, keys: Set[str]) -> bool:
    selection = await session.get(PublicationSelection, draft.id)
    if selection is None or not selection.platform_ids or not keys:
        return False
    if await get_draft_image(session, draft.id) is None:
        return False
    later = aliased(ControlRoute)
    rows = await session.execute(
        select(Destination.id, Destination.platform_id, ControlRoute.id)
        .join(Platform, Platform.id == Destination.platform_id)
        .join(ControlRoute, ControlRoute.destination_id == Destination.id)
        .where(
            Platform.id.in_(selection.platform_ids),
            Platform.enabled,
            Destination.enabled,
            Destination.language.in_(release_languages(draft)),
            ControlRoute.qualified_at.is_not(None),
            ControlRoute.adapter_key.in_(keys),
            ControlRoute.platform_version == Platform.version,
            ControlRoute.language == Destination.language,
            ControlRoute.destination_url == Destination.url,
            ~select(later.id)
            .where(later.destination_id == Destination.id, later.version > ControlRoute.version)
            .correlate(Destination, ControlRoute)
            .exists(),
        )
    )
    selected_platforms = set(
        await session.scalars(
            select(Destination.platform_id).where(
                Destination.id.in_(UUID(item) for item in selection.automatic_routes)
            )
        )
    )
    return any(
        selection.automatic_routes.get(str(destination)) == str(route)
        if platform in selected_platforms
        else True
        for destination, platform, route in rows
    )


async def _prepare_translations(
    session: AsyncSession, plan: ExternalPublicationPlan, draft: Draft, now: datetime
) -> None:
    original = await _current_revision(session, draft.id, draft.language)
    if original is not None:
        await enqueue_translations(
            session,
            draft,
            original,
            await current_revisions(session, draft.id),
            approval_id=plan.original_review_id,
            now=now,
            slot_key=as_utc(plan.slot_at).isoformat() if plan.slot_at is not None else None,
        )

        from aelev_media_engine.publication.variants import prepare_review_variants

        await prepare_review_variants(session, draft.id, plan.original_review_id)


async def _import_waiting_approvals(session: AsyncSession, now: datetime, limit: int) -> None:
    from aelev_media_engine.editorial.review import approved_source_clause

    latest = (
        select(EditorialReview.id)
        .where(
            EditorialReview.draft_id == Draft.id,
            or_(
                EditorialReview.stage == ReviewStage.ORIGINAL,
                (EditorialReview.stage == ReviewStage.LOCALIZED)
                & (EditorialReview.draft_version == Draft.version)
                & approved_source_clause(),
            ),
        )
        .order_by(EditorialReview.created_at.desc(), EditorialReview.id.desc())
        .limit(1)
        .correlate(Draft)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Draft, EditorialReview, PublicationSchedule)
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .outerjoin(PublicationSelection, PublicationSelection.draft_id == Draft.id)
        .join(EditorialReview, EditorialReview.id == latest)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
        .where(
            Draft.kind == MaterialKind.EXTERNAL,
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            publication_deadline() > now,
            ExternalPublicationPlan.draft_id.is_(None),
            ExternalRelease.draft_id.is_(None),
            EditorialReview.decision == ReviewDecision.ACCEPTED,
            EditorialReview.confirmed_explicitly,
            or_(
                PublicationSchedule.draft_id.is_not(None),
                PublicationSelection.draft_id.is_not(None),
            ),
        )
        .limit(limit)
        .with_for_update(of=Draft, skip_locked=True)
    )
    for draft, original, schedule in rows:
        await queue_external(
            session,
            draft,
            original,
            original.created_at,
            requeued_at=schedule.requeued_at if schedule else None,
        )


async def assign_external_slots(
    session: AsyncSession, now: datetime, limit: int, *, adapter_keys: Set[str]
) -> None:
    from aelev_media_engine.editorial.review import current_translation_approval

    await _import_waiting_approvals(session, now, limit)
    control = await _control(session)
    if control.paused or not control.external_daily_limit or not adapter_keys:
        return
    await session.execute(select(func.pg_advisory_xact_lock(PUBLICATION_PLAN_LOCK)))
    start, end = (
        await session.execute(select(*editorial_day_bounds(control.editorial_timezone, now)))
    ).one()
    quota = await _quota(session, control, now)
    booked = await session.scalar(
        select(func.count())
        .select_from(ExternalPublicationPlan)
        .join(Draft, Draft.id == ExternalPublicationPlan.draft_id)
        .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
        .where(
            ExternalPublicationPlan.slot_at >= start,
            ExternalPublicationPlan.slot_at < end,
            ExternalRelease.draft_id.is_(None),
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
        )
    )
    capacity = quota.daily_limit - quota.used - (booked or 0)
    zone = ZoneInfo(control.editorial_timezone)
    window_start, window_end = day_window(now.astimezone(zone).date(), zone)
    earliest = max(now, window_start)
    if capacity <= 0 or earliest >= window_end:
        return
    deadline = func.coalesce(
        ExternalPublicationPlan.requeued_at, Draft.published_at
    ) + literal_column("INTERVAL '336 hours'", type_=Interval())
    rows = await session.execute(
        select(ExternalPublicationPlan, Draft)
        .join(Draft, Draft.id == ExternalPublicationPlan.draft_id)
        .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
        .where(
            ExternalRelease.draft_id.is_(None),
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            ExternalPublicationPlan.queued_at < start,
            ExternalPublicationPlan.score.is_not(None),
            Draft.published_at <= now,
            deadline > earliest,
            or_(
                ExternalPublicationPlan.slot_until.is_(None),
                ExternalPublicationPlan.slot_until <= start,
            ),
        )
        .order_by(ExternalPublicationPlan.score.desc(), deadline, Draft.id)
        .with_for_update(of=ExternalPublicationPlan, skip_locked=True)
    )
    for plan, draft in rows:
        if capacity <= 0:
            break
        expires = external_expires_at(draft.kind, draft.published_at, requeued_at=plan.requeued_at)
        if expires is None or expires <= earliest:
            continue
        if not await current_translation_approval(session, draft, plan.original_review_id):
            continue
        if not await _ready_route(session, draft, adapter_keys):
            continue
        # Отбор занимает место в сутках. Точное время на каждой площадке задаёт общий календарь.
        plan.slot_at, plan.slot_until, plan.urgent = earliest, min(window_end, expires), False
        await _prepare_translations(session, plan, draft, now)
        capacity -= 1


async def reserve_urgent_external(
    session: AsyncSession, draft: Draft, *, adapter_keys: Set[str]
) -> ExternalPublicationPlan:
    from aelev_media_engine.editorial.review import current_translation_approval

    if await get_draft_image(session, draft.id) is None:
        raise PublicationConflict("Добавьте фото перед выпуском поста")
    control = await _control(session)
    if control.paused:
        raise PublicationConflict("Выпуск приостановлен")
    await session.execute(select(func.pg_advisory_xact_lock(PUBLICATION_PLAN_LOCK)))
    now = utc_now()
    plan = await session.get(
        ExternalPublicationPlan, draft.id, with_for_update=True, populate_existing=True
    )
    if plan is None:
        from aelev_media_engine.editorial.review import approved_source

        stage = (
            ReviewStage.LOCALIZED if await approved_source(session, draft) else ReviewStage.ORIGINAL
        )
        original_id = await session.scalar(
            select(EditorialReview.id)
            .where(EditorialReview.draft_id == draft.id, EditorialReview.stage == stage)
            .order_by(EditorialReview.created_at.desc(), EditorialReview.id.desc())
            .limit(1)
        )
        if original_id is None:
            raise PublicationConflict("Согласуйте оригинал внешнего поста")
        plan = ExternalPublicationPlan(
            draft_id=draft.id, original_review_id=original_id, queued_at=now
        )
        session.add(plan)
    if not await current_translation_approval(session, draft, plan.original_review_id):
        raise PublicationConflict("Согласуйте оригинал внешнего поста")
    if await session.get(ExternalRelease, draft.id) is not None:
        raise PublicationConflict("Отправка этого поста уже началась")
    expires = external_expires_at(draft.kind, draft.published_at, requeued_at=plan.requeued_at)
    if expires is None or expires <= now or draft.published_at is None or draft.published_at > now:
        raise PublicationConflict("Проверьте дату и срок актуальности оригинала")
    if not await _ready_route(session, draft, adapter_keys):
        raise PublicationConflict("Выберите площадку с проверенным автоматическим маршрутом")
    start, end = (
        await session.execute(select(*editorial_day_bounds(control.editorial_timezone, now)))
    ).one()
    if plan.urgent and plan.slot_at is not None and start <= plan.slot_at < end:
        return plan
    quota = await _quota(session, control, now)
    other = list(
        await session.scalars(
            select(ExternalPublicationPlan)
            .outerjoin(
                ExternalRelease, ExternalRelease.draft_id == ExternalPublicationPlan.draft_id
            )
            .where(
                ExternalPublicationPlan.draft_id != draft.id,
                ExternalPublicationPlan.slot_at >= start,
                ExternalPublicationPlan.slot_at < end,
                ExternalPublicationPlan.slot_until > now,
                ExternalRelease.draft_id.is_(None),
            )
            .order_by(
                ExternalPublicationPlan.score.asc().nulls_last(),
                ExternalPublicationPlan.slot_at.desc(),
            )
            .with_for_update(of=ExternalPublicationPlan)
        )
    )
    capacity = quota.daily_limit - quota.used - sum(row.urgent for row in other)
    if capacity <= 0:
        raise PublicationDeferred("Суточный лимит внешних материалов исчерпан")
    ordinary = [row for row in other if not row.urgent]
    for row in ordinary[: max(0, len(ordinary) - capacity + 1)]:
        clear_slot(row)
        row.queued_at = now
    plan.slot_at, plan.slot_until, plan.urgent = now, min(end, expires), True
    await _prepare_translations(session, plan, draft, now)
    return plan
