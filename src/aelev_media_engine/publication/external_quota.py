from datetime import date, datetime, time, timedelta
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, Interval, case, cast, func, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    ExternalRelease,
    PublicationDeliveryControl,
)
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred
from aelev_media_engine.publication.schemas import ExternalQuotaInput, ExternalQuotaView
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit

_EXTERNAL_QUOTA_LOCK = 205_112_155_807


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
    authorize(principal, Action.MANAGE_PUBLICATIONS)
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
) -> datetime:
    """Вызывать с удерживаемой блокировкой строки паузы и черновика."""
    await session.execute(select(func.pg_advisory_xact_lock(_EXTERNAL_QUOTA_LOCK)))
    now = utc_now()
    if as_utc(published_at) > now:
        raise PublicationDeferred("Время исходной публикации ещё не наступило")
    if as_utc(expires_at) <= now:
        raise PublicationConflict("Срок актуальности внешнего материала истёк")
    if await session.get(ExternalRelease, draft_id) is None:
        quota = await _quota(session, await _control(session), now)
        if quota.used >= quota.daily_limit:
            raise PublicationDeferred("Суточный лимит внешних материалов исчерпан")
        session.add(ExternalRelease(draft_id=draft_id, started_at=now))
    return now
