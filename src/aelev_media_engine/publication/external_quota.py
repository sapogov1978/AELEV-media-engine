from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, DateTime, Interval, case, cast, func, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.daily_slots import (
    PUBLICATION_PLAN_LOCK,
    WINDOW_END,
    WINDOW_START,
)
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    ExternalPublicationPlan,
    ExternalRelease,
    PublicationDeliveryControl,
)
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred
from aelev_media_engine.publication.schemas import (
    DevelopmentQuotaInput,
    DevelopmentQuotaView,
    ExternalQuotaInput,
    ExternalQuotaView,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


class UnknownEditorialTimezone(ValueError):
    pass


async def _control(session: AsyncSession, *, write: bool = False) -> PublicationDeliveryControl:
    query = select(PublicationDeliveryControl).where(
        PublicationDeliveryControl.id == DELIVERY_CONTROL_ID
    )
    if write:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.scalars(query)).one()


def editorial_day_bounds(
    zone: str, now: datetime
) -> tuple[ColumnElement[datetime], ColumnElement[datetime]]:
    zoned_type = DateTime(timezone=True)
    local_start = func.date_trunc("day", func.timezone(zone, cast(now, zoned_type)))
    local_end = local_start + literal(timedelta(days=1), Interval())
    return _editorial_boundary(zone, local_start), _editorial_boundary(zone, local_end)


def _editorial_boundary(zone: str, local_time: ColumnElement[datetime]) -> ColumnElement[datetime]:
    zoned_type = DateTime(timezone=True)
    day = literal(timedelta(days=1), Interval())
    boundary = func.timezone(zone, local_time, type_=zoned_type)
    previous = func.timezone(zone, local_time - day, type_=zoned_type)
    utc_previous = func.timezone("UTC", previous, type_=DateTime())
    alternative = func.timezone("UTC", utc_previous + day, type_=zoned_type)
    # При повторе полуночи берём её первый момент.
    return case(
        (func.timezone(zone, alternative) == local_time, func.least(boundary, alternative)),
        else_=boundary,
    )


def editorial_midnight(zone: str, day: date) -> ColumnElement[datetime]:
    return _editorial_boundary(zone, literal(datetime.combine(day, time.min), DateTime()))


async def development_quota(
    session: AsyncSession,
    principal: Principal,
    update: DevelopmentQuotaInput | None = None,
) -> DevelopmentQuotaView:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    control = await _control(session, write=update is not None)
    if update is not None:
        if (
            update.expected_limit is not None
            and update.expected_limit != control.development_daily_limit
        ):
            raise PublicationConflict("Лимит изменился. Откройте настройки снова.")
        if control.development_daily_limit != update.daily_limit:
            control.development_daily_limit = update.daily_limit
            record_audit(
                session,
                actor_id=principal.actor_id,
                subject_id=control.id,
                action="publication.development_quota_updated",
                now=utc_now(),
            )
    return DevelopmentQuotaView(daily_limit=control.development_daily_limit)


async def _quota(
    session: AsyncSession, control: PublicationDeliveryControl, now: datetime
) -> ExternalQuotaView:
    start, end = editorial_day_bounds(control.editorial_timezone, now)
    count = (
        select(func.count())
        .select_from(ExternalRelease)
        .where(
            ExternalRelease.started_at >= start,
            ExternalRelease.started_at < end,
        )
        .scalar_subquery()
    )
    resets_at, used = (await session.execute(select(end, count))).one()
    return ExternalQuotaView(
        daily_limit=control.external_daily_limit,
        timezone=control.editorial_timezone,
        used=used,
        resets_at=as_utc(resets_at),
    )


async def read_external_quota(session: AsyncSession, principal: Principal) -> ExternalQuotaView:
    authorize(principal, Action.PROCESS_INBOX)
    return await _quota(session, await _control(session), utc_now())


async def set_external_quota(
    session: AsyncSession,
    principal: Principal,
    data: ExternalQuotaInput,
    *,
    expected: tuple[int, str] | None = None,
) -> ExternalQuotaView:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    if not await session.scalar(
        text("SELECT EXISTS (SELECT 1 FROM pg_timezone_names WHERE name = :zone)"),
        {"zone": data.timezone},
    ):
        raise UnknownEditorialTimezone("Укажите часовой пояс IANA")
    control = await _control(session, write=True)
    if expected is not None and expected != (
        control.external_daily_limit,
        control.editorial_timezone,
    ):
        raise PublicationConflict("Настройки выпуска изменились. Откройте раздел снова.")
    now = utc_now()
    if (control.external_daily_limit, control.editorial_timezone) != (
        data.daily_limit,
        data.timezone,
    ):
        control.external_daily_limit = data.daily_limit
        control.editorial_timezone = data.timezone
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=control.id,
            action="publication.external_quota_updated",
            now=now,
        )
    return await _quota(session, control, now)


async def reserve_external_release(
    session: AsyncSession,
    draft_id: UUID,
    *,
    published_at: datetime,
    expires_at: datetime,
    now: datetime,
    ranked_external: bool = False,
) -> datetime:
    """Вызывать с удерживаемой блокировкой строки паузы и черновика."""
    await session.execute(select(func.pg_advisory_xact_lock(PUBLICATION_PLAN_LOCK)))
    if as_utc(published_at) > now:
        raise PublicationDeferred("Время исходной публикации ещё не наступило")
    if as_utc(expires_at) <= now:
        raise PublicationConflict("Срок актуальности внешнего материала истёк")
    if await session.get(ExternalRelease, draft_id) is None:
        plan = await session.get(ExternalPublicationPlan, draft_id, populate_existing=True)
        if (ranked_external or plan is not None) and (
            plan is None
            or plan.slot_at is None
            or plan.slot_until is None
            or not plan.slot_at <= now < plan.slot_until
        ):
            raise PublicationDeferred("Внешний пост ждёт назначенного времени")
        control = await _control(session)
        local_time = now.astimezone(ZoneInfo(control.editorial_timezone)).time()
        if plan is not None and not plan.urgent and not WINDOW_START <= local_time < WINDOW_END:
            raise PublicationDeferred("Внешний пост ждёт дневного окна выпуска")
        quota = await _quota(session, control, now)
        reserved = 0
        if plan is None or not plan.urgent:
            start, end = editorial_day_bounds(control.editorial_timezone, now)
            reserved = (
                await session.scalar(
                    select(func.count())
                    .select_from(ExternalPublicationPlan)
                    .outerjoin(
                        ExternalRelease,
                        ExternalRelease.draft_id == ExternalPublicationPlan.draft_id,
                    )
                    .where(
                        ExternalRelease.draft_id.is_(None),
                        ExternalPublicationPlan.urgent,
                        ExternalPublicationPlan.slot_at >= start,
                        ExternalPublicationPlan.slot_at < end,
                        ExternalPublicationPlan.slot_until > now,
                    )
                )
                or 0
            )
        if quota.used + reserved >= quota.daily_limit:
            raise PublicationDeferred("Суточный лимит внешних материалов исчерпан")
        session.add(ExternalRelease(draft_id=draft_id, started_at=now))
    return now
