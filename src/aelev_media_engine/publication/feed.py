from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    automatic_publication_time,
)
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    Destination,
    Platform,
    PublicationDeliveryControl,
)
from aelev_media_engine.security.access import Action, Principal, authorize


@dataclass(frozen=True)
class FeedPlatform:
    id: UUID
    name: str


@dataclass(frozen=True)
class FeedPost:
    platform_name: str
    published_at: datetime
    language: Language
    title: str | None
    text: str
    publication_url: str | None


@dataclass(frozen=True)
class PostFeed:
    timezone: str
    platforms: list[FeedPlatform]
    posts: list[FeedPost]


async def read_post_feed(
    session: AsyncSession,
    principal: Principal,
    *,
    platform_id: UUID | None,
    from_date: date | None,
    to_date: date | None,
    search: str | None,
    limit: int,
    offset: int,
    report_total: ReportTotal | None = None,
) -> PostFeed:
    authorize(principal, Action.VIEW_REPORTS)
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    timezone = control.editorial_timezone
    history = (
        select(AutomaticDeliveryAttempt.id)
        .join(Destination, Destination.id == AutomaticDeliveryAttempt.destination_id)
        .where(
            Destination.platform_id == Platform.id, AutomaticDeliveryAttempt.state == "published"
        )
    )
    platforms = [
        FeedPlatform(platform_id, name if deleted_at is None else f"{name} (удалена)")
        for platform_id, name, deleted_at in await session.execute(
            select(Platform.id, Platform.name, Platform.deleted_at)
            .where(or_(Platform.deleted_at.is_(None), history.exists()))
            .order_by(func.lower(Platform.name), Platform.id)
        )
    ]
    snapshot = AutomaticDeliveryAttempt.request_snapshot
    published = automatic_publication_time(prefer_provider_time=True)
    title, text = snapshot["title"].as_string(), snapshot["text"].as_string()
    local_date = cast(func.timezone(timezone, published), Date)
    statement = (
        select(
            Platform.name,
            published,
            snapshot["language"].as_string(),
            title,
            text,
            AutomaticDeliveryAttempt.provider_reference,
        )
        .select_from(AutomaticDeliveryAttempt)
        .join(Destination, Destination.id == AutomaticDeliveryAttempt.destination_id)
        .join(Platform, Platform.id == Destination.platform_id)
        .where(AutomaticDeliveryAttempt.state == "published", published.is_not(None))
    )
    if platform_id is not None:
        statement = statement.where(Platform.id == platform_id)
    if from_date is not None:
        statement = statement.where(local_date >= from_date)
    if to_date is not None:
        statement = statement.where(local_date <= to_date)
    if search:
        statement = statement.where(
            or_(
                title.collate("pg_unicode_fast").icontains(search, autoescape=True),
                text.collate("pg_unicode_fast").icontains(search, autoescape=True),
            )
        )
    if report_total:
        report_total(await count_rows(session, statement))
    rows = (
        await session.execute(
            statement.order_by(published.desc(), AutomaticDeliveryAttempt.id)
            .offset(offset)
            .limit(limit)
        )
    ).tuples()
    return PostFeed(
        timezone,
        platforms,
        [
            FeedPost(
                name,
                timestamp,
                Language(language),
                title,
                text,
                reference if reference and reference.startswith("https://") else None,
            )
            for name, timestamp, language, title, text, reference in rows
            if timestamp is not None
        ],
    )
