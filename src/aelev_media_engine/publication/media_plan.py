from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.editorial.service import current_original_titles, external_expires_at
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.development_queue import (
    PendingDevelopmentNews,
    pending_development_news,
)
from aelev_media_engine.publication.external_quota import editorial_midnight
from aelev_media_engine.publication.freshness import publication_deadline
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    DevelopmentRelease,
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    PublicationApproval,
    PublicationDeliveryControl,
    PublicationSchedule,
)
from aelev_media_engine.publication.schemas import (
    ApprovalBlock,
    ExternalPlanView,
    PublicationPreview,
    Target,
)
from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.service import active_development_sources, development_history_ready

_DAYS = 14
type PlanTiming = Literal["started", "scheduled", "forecast"]
type PlanBlock = (
    ApprovalBlock
    | Literal[
        "approval_stale",
        "paused",
        "missing_source_date",
        "development_import_pending",
        "development_head_pending",
        "source_not_current",
        "quota_unavailable",
        "expires_before_slot",
        "external_rank_pending",
        "external_selection_pending",
    ]
)
type DeliveryState = Literal[
    "pending", "started", "published", "cancelled", "absent", "reserved", "accepted", "unknown"
]


class InvalidPlanWindow(ValueError):
    pass


class PlanDestination(BaseModel):
    destination_id: UUID
    platform: str
    language: Language
    title: str | None = None
    url: str
    mode: Literal["manual", "automatic"]
    state: DeliveryState = "pending"
    attempt_id: UUID | None = None
    started_at: datetime | None = None
    publication_url: str | None = None
    provider_post_id: str | None = None


class PlanEntry(BaseModel):
    draft_id: UUID
    kind: MaterialKind
    title: str | None = None
    approval_id: UUID | None
    timing: PlanTiming | None = None
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    source_revision_id: UUID | None = None
    source_published_at: datetime | None = None
    expires_at: datetime | None = None
    blocker: PlanBlock | None = None
    destinations: list[PlanDestination]
    external_plan: ExternalPlanView | None = None


class PlanQuota(BaseModel):
    limit: int
    used: int = 0
    forecast: int = 0


class PlanDay(BaseModel):
    date: date
    development: PlanQuota
    external: PlanQuota
    entries: list[PlanEntry] = Field(default_factory=list)


class MediaPlan(BaseModel):
    timezone: str
    as_of: datetime
    paused: bool
    days: list[PlanDay]
    unscheduled: list[PlanEntry]


@dataclass(frozen=True, slots=True)
class _Delivery:
    state: DeliveryState
    attempt_id: UUID | None = None
    started_at: datetime | None = None
    publication_url: str | None = None
    provider_post_id: str | None = None


type _Deliveries = dict[tuple[UUID, UUID, str], _Delivery]


@dataclass(frozen=True, slots=True)
class _Calendar:
    dates: tuple[date, ...]
    boundaries: tuple[datetime, ...]

    def day_of(self, instant: datetime) -> date | None:
        index = bisect_right(self.boundaries, instant) - 1
        return self.dates[index] if 0 <= index < len(self.dates) else None

    def intervals(self) -> Iterator[tuple[date, datetime, datetime]]:
        return zip(self.dates, self.boundaries[:-1], self.boundaries[1:], strict=True)


def _instant(value: datetime | None) -> datetime | None:
    return None if value is None else as_utc(value)


async def _read_calendar(session: AsyncSession, zone: ZoneInfo, first: date) -> _Calendar:
    try:
        dates = tuple(first + timedelta(days=offset) for offset in range(_DAYS + 1))
        for day in (dates[0], dates[-1]):
            datetime.combine(day, time.min, zone).replace(fold=1).astimezone(UTC)
    except OverflowError:
        raise InvalidPlanWindow("Укажите дату, для которой доступны все 14 дней плана") from None
    row = (
        await session.execute(select(*(editorial_midnight(zone.key, day) for day in dates)))
    ).one()
    return _Calendar(dates[:-1], tuple(as_utc(instant) for instant in row))


async def _delivery_results(session: AsyncSession, draft_ids: set[UUID]) -> dict[UUID, _Deliveries]:
    results: dict[UUID, _Deliveries] = defaultdict(dict)
    successor = aliased(ManualDeliveryAttempt)
    manual = await session.scalars(
        select(ManualDeliveryAttempt)
        .where(
            ManualDeliveryAttempt.draft_id.in_(draft_ids),
            ~select(successor.id)
            .where(successor.retry_from_id == ManualDeliveryAttempt.id)
            .exists(),
        )
        .order_by(ManualDeliveryAttempt.started_at.asc().nulls_first(), ManualDeliveryAttempt.id)
    )
    for attempt in manual:
        key = (attempt.approval_id, attempt.destination_id, attempt.destination_url)
        results[attempt.draft_id][key] = _Delivery(
            attempt.state, attempt.id, _instant(attempt.started_at), attempt.publication_url
        )
    automatic = await session.execute(
        select(
            AutomaticDeliveryIntent,
            AutomaticDeliveryAttempt.id,
            AutomaticDeliveryAttempt.state,
            AutomaticDeliveryAttempt.reserved_at,
            AutomaticDeliveryAttempt.provider_post_id,
        )
        .where(AutomaticDeliveryIntent.draft_id.in_(draft_ids))
        .outerjoin(
            AutomaticDeliveryAttempt,
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
        )
    )
    for intent, attempt_id, state, reserved_at, provider_post_id in automatic:
        key = (intent.approval_id, intent.destination_id, intent.destination_url)
        results[intent.draft_id][key] = _Delivery(
            "cancelled" if intent.cancelled_at else state or "pending",
            attempt_id,
            _instant(reserved_at),
            provider_post_id=provider_post_id,
        )
    return results


def _destination(
    target: Target, delivery: _Delivery, titles: dict[UUID, str | None]
) -> PlanDestination:
    return PlanDestination(
        destination_id=target.destination_id,
        platform=target.platform_name,
        language=target.language,
        title=titles.get(target.revision_id) if target.revision_id is not None else None,
        url=target.url,
        mode=target.mode,
        state=delivery.state,
        attempt_id=delivery.attempt_id,
        started_at=delivery.started_at,
        publication_url=delivery.publication_url,
        provider_post_id=delivery.provider_post_id,
    )


def _destinations(
    current: PublicationApproval,
    deliveries: _Deliveries,
    approvals: dict[UUID, PublicationApproval],
    titles: dict[UUID, str | None],
) -> list[PlanDestination]:
    targets: list[PlanDestination] = []
    occupied_urls: set[str] = set()
    for (approval_id, destination_id, url), delivery in deliveries.items():
        if approval_id == current.id or delivery.started_at is None:
            continue
        occupied = delivery.state in {
            "started",
            "reserved",
            "accepted",
            "unknown",
            "published",
        }
        for item in approvals[approval_id].targets:
            target = Target.model_validate(item)
            if target.destination_id != destination_id or target.url != url:
                continue
            if occupied or target.mode == "manual":
                targets.append(_destination(target, delivery, titles))
            if occupied:
                occupied_urls.add(url)
            break
    for item in current.targets:
        target = Target.model_validate(item)
        key = (target.destination_id, target.url)
        if target.url not in occupied_urls:
            delivery = deliveries.get((current.id, *key), _Delivery("pending"))
            if target.mode == "automatic" or delivery.started_at is not None:
                targets.append(_destination(target, delivery, titles))
    return targets


def _ready_destinations(
    approval: PublicationApproval, preview: PublicationPreview
) -> set[tuple[UUID, str]]:
    routes = {
        (option.destination_id, option.destination_url, option.route_id, option.route_version)
        for option in preview.available_automatic_routes
    }
    available = {
        (
            target.platform_id,
            target.destination_id,
            target.language,
            target.url,
        )
        for target in preview.targets
        if (target.destination_id, target.url, target.route_id, target.route_version) in routes
    }
    return {
        (target.destination_id, target.url)
        for item in approval.targets
        if (target := Target.model_validate(item)).mode == "automatic"
        and (
            target.platform_id,
            target.destination_id,
            target.language,
            target.url,
        )
        in available
    }


async def _entries(
    session: AsyncSession,
    principal: Principal,
    *,
    start: datetime,
    end: datetime,
    paused: bool,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> list[tuple[PlanEntry, datetime | None]]:
    rows = (
        await session.execute(
            select(
                Draft,
                PublicationSchedule,
                DevelopmentRelease.started_at,
                ExternalRelease.started_at,
            )
            .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
            .outerjoin(DevelopmentRelease, DevelopmentRelease.draft_id == Draft.id)
            .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
            .where(
                or_(
                    PublicationSchedule.scheduled_at.is_(None),
                    PublicationSchedule.scheduled_at < end,
                    select(ManualDeliveryAttempt.id)
                    .where(
                        ManualDeliveryAttempt.draft_id == Draft.id,
                        ManualDeliveryAttempt.started_at < end,
                        or_(
                            ManualDeliveryAttempt.started_at >= start,
                            ManualDeliveryAttempt.state == "started",
                        ),
                    )
                    .exists(),
                    select(AutomaticDeliveryAttempt.id)
                    .where(
                        AutomaticDeliveryAttempt.draft_id == Draft.id,
                        AutomaticDeliveryAttempt.reserved_at >= start,
                        AutomaticDeliveryAttempt.reserved_at < end,
                    )
                    .exists(),
                )
            )
            .order_by(Draft.created_at, Draft.id)
        )
    ).all()
    draft_ids = {draft.id for draft, _, _, _ in rows}
    if not draft_ids:
        return []
    results = await _delivery_results(session, draft_ids)
    approval_ids = {schedule.approval_id for _, schedule, _, _ in rows}
    approval_ids.update(key[0] for deliveries in results.values() for key in deliveries)
    approvals = {
        approval.id: approval
        for approval in await session.scalars(
            select(PublicationApproval).where(PublicationApproval.id.in_(approval_ids))
        )
    }
    revision_ids = {
        target.revision_id
        for approval in approvals.values()
        for payload in approval.targets
        if (target := Target.model_validate(payload)).revision_id is not None
    }
    revisions = await session.execute(
        select(DraftRevision.id, DraftRevision.title).where(DraftRevision.id.in_(revision_ids))
    )
    titles = {revision_id: title for revision_id, title in revisions}
    entries: list[tuple[PlanEntry, datetime | None]] = []
    for draft, schedule, development_start, external_start in rows:
        deliveries = results[draft.id]
        approval = approvals[schedule.approval_id]
        targets = _destinations(approval, deliveries, approvals, titles)
        if not targets and approval.targets:
            continue
        started_at = _instant(development_start or external_start)
        if started_at is None:
            started_at = min(
                (target.started_at for target in targets if target.started_at is not None),
                default=None,
            )
        pending = any(target.state == "pending" for target in targets)
        open_attempt = any(
            target.state in {"started", "reserved", "accepted", "unknown"} for target in targets
        )
        recent_attempt = any(
            target.started_at is not None and start <= target.started_at < end for target in targets
        )
        if (
            started_at is not None
            and started_at < start
            and approval.targets
            and not (pending or open_attempt or recent_attempt)
        ):
            continue
        blocker: PlanBlock | None = None if approval.targets else "choose_destinations"
        if pending:
            preview = await get_preview(
                session,
                principal,
                draft.id,
                lock_source_policy=False,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            blocker = preview.blocker
            ready = _ready_destinations(approval, preview)
            if blocker in (None, "automatic_route_unavailable"):
                targets = [
                    target
                    for target in targets
                    if target.state != "pending" or (target.destination_id, target.url) in ready
                ]
            if blocker is None and (
                preview.approval is None
                or not preview.approval.current
                or preview.approval.id != schedule.approval_id
            ):
                blocker = "approval_stale"
            if blocker is None and not ready:
                blocker = "automatic_route_unavailable"
            if blocker is None and paused:
                blocker = "paused"
        scheduled_start = min(
            (
                delivery.started_at
                for (approval_id, _, _), delivery in deliveries.items()
                if approval_id == schedule.approval_id and delivery.started_at is not None
            ),
            default=None,
        )
        entry = PlanEntry(
            draft_id=draft.id,
            kind=draft.kind,
            approval_id=schedule.approval_id,
            started_at=started_at,
            scheduled_at=_instant(schedule.scheduled_at),
            source_revision_id=draft.source_revision_id,
            source_published_at=_instant(draft.published_at),
            expires_at=external_expires_at(
                draft.kind, draft.published_at, requeued_at=schedule.requeued_at
            ),
            blocker=blocker,
            destinations=targets,
        )
        if started_at is not None and (
            blocker == "choose_destinations"
            or (pending and blocker == "automatic_route_unavailable")
        ):
            entries.append(
                (entry.model_copy(update={"started_at": None, "destinations": []}), None)
            )
            if not entry.destinations:
                continue
            entry.blocker = None
        entries.append((entry, scheduled_start))
    return entries


def _estimate(
    days: dict[date, PlanDay],
    calendar: _Calendar,
    zone: ZoneInfo,
    entry: PlanEntry,
    *,
    available_at: datetime,
) -> bool:
    available_date = available_at.astimezone(zone).date()
    for local_date, start, end in calendar.intervals():
        earliest = max(available_at, start)
        if local_date < available_date or earliest >= end:
            continue
        if entry.expires_at is not None and earliest >= entry.expires_at:
            entry.blocker = "expires_before_slot"
            return False
        day = days[local_date]
        quota = day.development if entry.kind == MaterialKind.DEVELOPMENT else day.external
        if quota.used + quota.forecast < quota.limit:
            quota.forecast += 1
            entry.timing = "forecast"
            day.entries.append(entry)
            return True
    entry.blocker = "quota_unavailable"
    return False


def _place_scheduled(
    entry: PlanEntry,
    days: dict[date, PlanDay],
    calendar: _Calendar,
    unscheduled: list[PlanEntry],
) -> None:
    assert entry.scheduled_at is not None
    entry.timing = "scheduled"
    scheduled_date = calendar.day_of(entry.scheduled_at)
    if scheduled_date is not None:
        days[scheduled_date].entries.append(entry)
    elif entry.scheduled_at < calendar.boundaries[0] and (
        entry.blocker == "automatic_route_unavailable"
        or any(target.state == "pending" for target in entry.destinations)
    ):
        unscheduled.append(entry)


def _place_started(
    entry: PlanEntry,
    days: dict[date, PlanDay],
    calendar: _Calendar,
    unscheduled: list[PlanEntry],
    *,
    scheduled_start: datetime | None,
) -> None:
    assert entry.started_at is not None
    first_day = calendar.day_of(entry.started_at)
    groups: dict[date, list[PlanDestination]] = defaultdict(list)
    ongoing = []
    scheduled = []
    pending_start = entry.started_at if entry.scheduled_at is None else scheduled_start
    for target in entry.destinations:
        instant = target.started_at or pending_start
        if instant is None:
            scheduled.append(target)
            continue
        local_date = calendar.day_of(instant)
        if local_date is not None:
            groups[local_date].append(target)
        elif instant < calendar.boundaries[0] and target.state in {
            "pending",
            "started",
            "reserved",
            "accepted",
            "unknown",
        }:
            ongoing.append(target)
    for date_key, targets in groups.items():
        started_at = (
            entry.started_at
            if date_key == first_day
            else min(target.started_at for target in targets if target.started_at is not None)
        )
        days[date_key].entries.append(
            entry.model_copy(
                update={"timing": "started", "started_at": started_at, "destinations": targets}
            )
        )
    if ongoing:
        unscheduled.append(entry.model_copy(update={"timing": "started", "destinations": ongoing}))
    if scheduled:
        _place_scheduled(
            entry.model_copy(update={"started_at": None, "destinations": scheduled}),
            days,
            calendar,
            unscheduled,
        )


async def _counts(
    session: AsyncSession, calendar: _Calendar
) -> tuple[Counter[date], Counter[date]]:
    start, end = calendar.boundaries[0], calendar.boundaries[-1]
    development = await session.scalars(
        select(DevelopmentRelease.started_at).where(
            DevelopmentRelease.started_at >= start, DevelopmentRelease.started_at < end
        )
    )
    external = await session.scalars(
        select(ExternalRelease.started_at).where(
            ExternalRelease.started_at >= start, ExternalRelease.started_at < end
        )
    )
    return (
        Counter(day for instant in development if (day := calendar.day_of(instant)) is not None),
        Counter(day for instant in external if (day := calendar.day_of(instant)) is not None),
    )


async def read_media_plan(
    session: AsyncSession,
    principal: Principal,
    *,
    start_date: date | None = None,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> MediaPlan:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    zone = ZoneInfo(control.editorial_timezone)
    now = utc_now()
    first = start_date or now.astimezone(zone).date()
    calendar = await _read_calendar(session, zone, first)
    start, end = calendar.boundaries[0], calendar.boundaries[-1]
    development_counts, external_counts = await _counts(session, calendar)
    days = {}
    for day_date in calendar.dates:
        days[day_date] = PlanDay(
            date=day_date,
            development=PlanQuota(limit=1, used=development_counts[day_date]),
            external=PlanQuota(limit=control.external_daily_limit, used=external_counts[day_date]),
        )
    sources = await active_development_sources(session)
    entries = await _entries(
        session,
        principal,
        start=start,
        end=end,
        paused=control.paused,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    existing = {entry.draft_id for entry, _ in entries}
    planned = (
        (
            await session.execute(
                select(ExternalPublicationPlan, Draft, ExternalRelease.started_at)
                .join(Draft, Draft.id == ExternalPublicationPlan.draft_id)
                .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
                .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
                .where(
                    Draft.archived_at.is_(None),
                    or_(
                        Draft.id.in_(existing),
                        ExternalRelease.draft_id.is_(None)
                        & (publication_deadline(ranked=True) > now),
                    ),
                )
                .order_by(
                    ExternalPublicationPlan.score.desc().nulls_last(), Draft.published_at, Draft.id
                )
            )
        )
        .tuples()
        .all()
    )
    ranked = {plan.draft_id: plan for plan, _, _ in planned}
    for plan, draft, release_started in planned:
        if draft.id in existing or release_started is not None:
            continue
        expiration = external_expires_at(
            draft.kind, draft.published_at, requeued_at=plan.requeued_at
        )
        if expiration is None or expiration <= now:
            continue
        entries.append(
            (
                PlanEntry(
                    draft_id=draft.id,
                    kind=draft.kind,
                    approval_id=None,
                    source_revision_id=draft.source_revision_id,
                    source_published_at=draft.published_at,
                    expires_at=expiration,
                    blocker="review_pending",
                    destinations=[],
                ),
                None,
            )
        )
    unscheduled: list[PlanEntry] = []
    development: dict[UUID, PlanEntry] = {}
    external = []
    for entry, scheduled_start in entries:
        reservation = ranked.get(entry.draft_id)
        if reservation is not None:
            entry.external_plan = ExternalPlanView.model_validate(reservation).model_copy(
                update={"started": entry.started_at is not None}
            )
            if entry.started_at is None:
                if entry.expires_at is not None and entry.expires_at <= now:
                    continue
                if reservation.slot_until is not None and reservation.slot_until > now:
                    entry.scheduled_at = reservation.slot_at
                    _place_scheduled(entry, days, calendar, unscheduled)
                    assert entry.scheduled_at is not None
                    scheduled_day = calendar.day_of(entry.scheduled_at)
                    if scheduled_day is not None:
                        days[scheduled_day].external.forecast += 1
                else:
                    entry.blocker = (
                        "external_rank_pending"
                        if reservation.score is None
                        else "external_selection_pending"
                    )
                    unscheduled.append(entry)
                continue
        if entry.blocker == "choose_destinations" and not entry.destinations:
            unscheduled.append(entry)
            continue
        if entry.started_at is not None:
            _place_started(entry, days, calendar, unscheduled, scheduled_start=scheduled_start)
            continue
        if entry.scheduled_at is not None:
            _place_scheduled(entry, days, calendar, unscheduled)
            continue
        if not any(target.state == "pending" for target in entry.destinations):
            unscheduled.append(entry)
            continue
        if entry.kind == MaterialKind.DEVELOPMENT and entry.source_revision_id is not None:
            development[entry.draft_id] = entry
        elif entry.kind == MaterialKind.EXTERNAL:
            external.append(entry)

    history_ready = development_history_ready(sources)
    current_development_ids: set[UUID] = set()
    if history_ready:
        candidates: dict[UUID, list[PendingDevelopmentNews]] = defaultdict(list)
        async for news in pending_development_news(session, principal, sources):
            candidates[news.revision_id].append(news)
            if news.draft_id is not None:
                current_development_ids.add(news.draft_id)
        head_blocked = False
        for revisions in candidates.values():
            for news in revisions:
                candidate = development.get(news.draft_id) if news.draft_id is not None else None
                if candidate is not None and candidate.blocker is None:
                    break
            else:
                head_blocked = True
                continue
            assert candidate is not None
            entry = candidate
            development.pop(entry.draft_id)
            if entry.blocker is None and head_blocked:
                entry.blocker = "development_head_pending"
            if entry.blocker is not None or not _estimate(
                days, calendar, zone, entry, available_at=max(now, as_utc(news.published_at))
            ):
                head_blocked = True
                unscheduled.append(entry)
    importing_sources = {source.id for source in sources if source.initial_completed_at is None}
    importing_revisions: set[UUID] = set()
    if development and importing_sources:
        importing_revisions.update(
            await session.scalars(
                select(SourceRevision.id).where(
                    SourceRevision.id.in_(
                        [entry.source_revision_id for entry in development.values()]
                    ),
                    SourceRevision.source_id.in_(importing_sources),
                )
            )
        )
    for entry in development.values():
        if entry.blocker is None:
            if entry.source_revision_id in importing_revisions:
                entry.blocker = "development_import_pending"
            elif entry.draft_id in current_development_ids:
                entry.blocker = "development_head_pending"
            else:
                entry.blocker = "source_not_current"
        unscheduled.append(entry)

    for entry in sorted(
        external,
        key=lambda item: (
            item.source_published_at or datetime.max.replace(tzinfo=UTC),
            item.draft_id,
        ),
    ):
        if entry.source_published_at is None:
            entry.blocker = entry.blocker or "missing_source_date"
        if entry.blocker is not None or not _estimate(
            days, calendar, zone, entry, available_at=max(now, entry.source_published_at or now)
        ):
            unscheduled.append(entry)
    for day in days.values():
        day.entries.sort(
            key=lambda item: (
                item.started_at or item.scheduled_at or datetime.max.replace(tzinfo=UTC)
            )
        )
    visible = [
        entry
        for entry in [*unscheduled, *(item for day in days.values() for item in day.entries)]
        if entry.blocker not in {"source_unavailable", "source_not_current"}
    ]
    titles = await current_original_titles(session, {entry.draft_id for entry in visible})
    for entry in visible:
        entry.title = titles.get(entry.draft_id)
    return MediaPlan(
        timezone=control.editorial_timezone,
        as_of=now,
        paused=control.paused,
        days=list(days.values()),
        unscheduled=unscheduled,
    )
