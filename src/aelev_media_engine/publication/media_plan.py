from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import chain
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select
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
from aelev_media_engine.publication.automatic_operator import pending_retry_count
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    editor_confirms_delivery,
)
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_transport import REJECTION_MESSAGES, ControlRejection
from aelev_media_engine.publication.daily_slots import (
    PUBLICATION_PLAN_LOCK,
    SLOT_GRACE,
    day_window,
    interleave,
    saved_slots,
    spread,
)
from aelev_media_engine.publication.development_queue import (
    PendingDevelopmentNews,
    development_skipped_on_platform,
    pending_development_news,
)
from aelev_media_engine.publication.external_quota import editorial_midnight
from aelev_media_engine.publication.freshness import effective_requeue, publication_deadline
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    Destination,
    DevelopmentPlatformRelease,
    DevelopmentRelease,
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    OwnReleaseRequest,
    Platform,
    PublicationApproval,
    PublicationDaySlot,
    PublicationDeliveryControl,
    PublicationSchedule,
    PublicationSelection,
)
from aelev_media_engine.publication.registry import PlatformNotFound, publication_adapter_keys
from aelev_media_engine.publication.schemas import (
    ApprovalBlock,
    ExternalPlanView,
    PublicationPreview,
    Target,
)
from aelev_media_engine.publication.variants import queue_overlong_texts
from aelev_media_engine.security.access import Action, Principal, authorize, principal_for_actor
from aelev_media_engine.security.models import EDITOR_ROLES, Actor, ActorRole
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.service import (
    active_development_sources,
    development_history_ready,
    draft_source_removed,
)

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
        "preparing_texts",
    ]
)
type DeliveryState = Literal[
    "pending", "started", "published", "cancelled", "absent", "reserved", "accepted", "unknown"
]


class InvalidPlanWindow(ValueError):
    pass


class PendingConfirmation(BaseModel):
    intent_id: UUID
    send_number: int


class PlanDestination(BaseModel):
    destination_id: UUID
    platform: str
    language: Language
    title: str | None = None
    url: str
    mode: Literal["manual", "automatic"]
    rejection: ControlRejection | None = None
    rejection_message: str | None = None
    state: DeliveryState = "pending"
    attempt_id: UUID | None = None
    confirmation: PendingConfirmation | None = None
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


class PlanPlatform(BaseModel):
    id: UUID
    name: str


async def plan_platforms(
    session: AsyncSession,
    principal: Principal,
    automatic_adapter_keys: Set[str],
    *,
    platform_id: UUID | None = None,
) -> list[PlanPlatform]:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    installed = publication_adapter_keys() | set(automatic_adapter_keys)
    # Старые подключения могут хранить ключ адаптера только в маршруте аккаунта.
    latest_adapter = (
        select(
            case(
                (
                    (ControlRoute.platform_version == Platform.version)
                    & (ControlRoute.destination_url == Destination.url)
                    & (ControlRoute.language == Destination.language),
                    ControlRoute.adapter_key,
                )
            )
        )
        .where(ControlRoute.destination_id == Destination.id)
        .order_by(ControlRoute.version.desc())
        .limit(1)
        .correlate(Destination, Platform)
        .scalar_subquery()
    )
    legacy_route = (
        select(Destination.id)
        .where(
            Destination.platform_id == Platform.id,
            Destination.enabled,
            latest_adapter.in_(installed),
        )
        .exists()
    )
    query = (
        select(Platform.id, Platform.name)
        .where(
            Platform.enabled,
            or_(Platform.adapter_key.in_(installed), Platform.adapter_key.is_(None) & legacy_route),
        )
        .order_by(Platform.name, Platform.id)
    )
    if platform_id is not None:
        query = query.where(Platform.id == platform_id)
    rows = await session.execute(query)
    return [PlanPlatform(id=row.id, name=row.name) for row in rows]


class MediaPlan(BaseModel):
    platform: PlanPlatform
    waiting_for_retry: int = 0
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
    target: Target | None = None
    rejection: ControlRejection | None = None
    confirmation: PendingConfirmation | None = None


type _Deliveries = dict[tuple[UUID, UUID, str], _Delivery]


@dataclass(frozen=True, slots=True)
class _Calendar:
    dates: tuple[date, ...]
    boundaries: tuple[datetime, ...]

    def day_of(self, instant: datetime) -> date | None:
        index = bisect_right(self.boundaries, instant) - 1
        return self.dates[index] if 0 <= index < len(self.dates) else None


def _instant(value: datetime | None) -> datetime | None:
    return None if value is None else as_utc(value)


async def _read_calendar(
    session: AsyncSession, zone: ZoneInfo, first: date, length: int
) -> _Calendar:
    try:
        dates = tuple(first + timedelta(days=offset) for offset in range(length + 1))
        for day in (dates[0], dates[-1]):
            datetime.combine(day, time.min, zone).replace(fold=1).astimezone(UTC)
    except OverflowError:
        raise InvalidPlanWindow("Укажите дату, для которой доступны все 14 дней плана") from None
    row = (
        await session.execute(select(*(editorial_midnight(zone.key, day) for day in dates)))
    ).one()
    return _Calendar(dates[:-1], tuple(as_utc(instant) for instant in row))


async def _delivery_results(
    session: AsyncSession, draft_ids: set[UUID], editor_keys: Set[str] = frozenset()
) -> dict[UUID, _Deliveries]:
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
            AutomaticDeliveryAttempt.rejection,
            AutomaticDeliveryAttempt.adapter_key,
            AutomaticDeliveryAttempt.send_number,
        )
        .where(AutomaticDeliveryIntent.draft_id.in_(draft_ids))
        .outerjoin(
            AutomaticDeliveryAttempt,
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
        )
    )
    for row in automatic:
        intent, attempt_id, state, reserved_at, provider_post_id, rejection, adapter, number = row
        key = (intent.approval_id, intent.destination_id, intent.destination_url)
        results[intent.draft_id][key] = _Delivery(
            "cancelled" if intent.cancelled_at else state or "pending",
            attempt_id,
            _instant(reserved_at),
            provider_post_id=provider_post_id,
            rejection=rejection,
            confirmation=PendingConfirmation(intent_id=intent.id, send_number=number)
            if not intent.cancelled_at
            and state in {"accepted", "unknown"}
            and adapter in editor_keys
            else None,
            target=Target.model_validate(intent.development_target)
            if intent.development_target
            else None,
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
        rejection=delivery.rejection,
        rejection_message=REJECTION_MESSAGES.get(delivery.rejection)
        if delivery.rejection
        else None,
        attempt_id=delivery.attempt_id,
        confirmation=delivery.confirmation,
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


def _development_entries(
    draft: Draft,
    approval: PublicationApproval,
    deliveries: _Deliveries,
    approvals: dict[UUID, PublicationApproval],
    titles: dict[UUID, str | None],
    preview: PublicationPreview,
    start: datetime,
    paused: bool,
    platform: PlanPlatform,
    skipped: bool,
    removed: bool,
) -> Iterator[tuple[PlanEntry, datetime | None]]:
    active = {
        target.destination_id: target
        for target in preview.targets
        if target.platform_id == platform.id
    }
    excluded = set(draft.excluded_development_channels)
    destinations: list[PlanDestination] = []
    occupied = set()
    for (approval_id, dest_id, url), result in deliveries.items():
        if (dest_id in excluded or skipped) and (
            result.started_at is None or result.state == "absent"
        ):
            continue
        if result.started_at is None and approval_id != approval.id:
            continue
        historical = result.target or next(
            (
                Target.model_validate(item)
                for item in approvals[approval_id].targets
                if item["destination_id"] == str(dest_id) and item["url"] == url
            ),
            None,
        )
        if historical is not None and historical.platform_id == platform.id:
            destinations.append(
                _destination(
                    historical.model_copy(update={"platform_name": platform.name}),
                    result,
                    titles,
                )
            )
            occupied.add((dest_id, url))
    ready_ids = {
        target.destination_id for target in active.values() if target.route_version is not None
    }
    for target in active.values():
        if not removed and (target.destination_id, target.url) not in occupied:
            destinations.append(_destination(target, _Delivery("pending"), titles))
    if removed:
        destinations = [target for target in destinations if target.state == "published"]
    if not destinations and (skipped or removed):
        return
    started = min((t.started_at for t in destinations if t.started_at), default=None)
    if started and started < start and all(t.state == "published" for t in destinations):
        return
    development_blocker: PlanBlock | None = None
    if not started:
        if preview.blocker == "cover_required":
            development_blocker = "cover_required"
        elif not preview.approval or not preview.approval.current:
            development_blocker = "approval_stale"
        elif not any(t.destination_id in ready_ids for t in destinations):
            development_blocker = "automatic_route_unavailable"
        elif paused:
            development_blocker = "paused"
    entry = PlanEntry(
        draft_id=draft.id,
        kind=draft.kind,
        approval_id=approval.id,
        source_revision_id=draft.source_revision_id,
        source_published_at=_instant(draft.published_at),
        started_at=started,
        blocker=development_blocker,
        destinations=destinations,
    )
    yield entry, started


async def _entries(
    session: AsyncSession,
    principal: Principal,
    *,
    platform: PlanPlatform,
    destination_ids: set[UUID],
    start: datetime,
    end: datetime,
    paused: bool,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
    include_titles: bool,
) -> tuple[list[tuple[PlanEntry, datetime | None]], list[PlanEntry]]:
    rows = (
        await session.execute(
            select(
                Draft,
                PublicationSchedule,
                effective_requeue(),
                ExternalRelease.started_at,
                (Draft.kind == MaterialKind.DEVELOPMENT)
                & development_skipped_on_platform(platform.id),
                draft_source_removed(),
            )
            .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
            .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
            .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
            .where(
                Draft.deleted_at.is_(None),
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
                ),
            )
            .order_by(Draft.created_at, Draft.id)
        )
    ).all()
    draft_ids = {draft.id for draft, *_ in rows}
    if not draft_ids:
        return [], []
    editor_keys = {
        key
        for key, adapter in (automatic_adapters or {}).items()
        if key in automatic_adapter_keys and editor_confirms_delivery(adapter)
    }
    results = await _delivery_results(session, draft_ids, editor_keys)
    approval_ids = {schedule.approval_id for _, schedule, *_ in rows}
    approval_ids.update(key[0] for deliveries in results.values() for key in deliveries)
    approvals = {
        approval.id: approval
        for approval in await session.scalars(
            select(PublicationApproval).where(PublicationApproval.id.in_(approval_ids))
        )
    }
    titles: dict[UUID, str | None] = {}
    if include_titles:
        revision_ids = {
            target.revision_id
            for approval in approvals.values()
            for payload in approval.targets
            if (target := Target.model_validate(payload)).revision_id is not None
        }
        revisions = await session.execute(
            select(DraftRevision.id, DraftRevision.title).where(DraftRevision.id.in_(revision_ids))
        )
        titles = dict(revisions.tuples().all())
    entries: list[tuple[PlanEntry, datetime | None]] = []
    waiting_for_routes: list[PlanEntry] = []
    for draft, schedule, requeued_at, external_start, skipped, removed in rows:
        deliveries = results[draft.id]
        approval = approvals[schedule.approval_id]
        if draft.kind is MaterialKind.DEVELOPMENT:
            preview = await get_preview(
                session,
                principal,
                draft.id,
                lock_source_policy=False,
                lock_draft=False,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            entries.extend(
                _development_entries(
                    draft,
                    approval,
                    deliveries,
                    approvals,
                    titles,
                    preview,
                    start,
                    paused,
                    platform,
                    skipped,
                    removed,
                )
            )
            continue
        targets = _destinations(approval, deliveries, approvals, titles)
        if removed:
            targets = [target for target in targets if target.state == "published"]
        if draft.kind is MaterialKind.OWN:
            targets = [target for target in targets if target.destination_id in destination_ids]
        if not targets and approval.targets:
            continue
        started_at = _instant(external_start)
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
        waiting_for_platform_route = False
        if pending:
            preview = await get_preview(
                session,
                principal,
                draft.id,
                lock_source_policy=False,
                lock_draft=False,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            blocker = preview.blocker
            ready = _ready_destinations(approval, preview)
            if draft.kind is MaterialKind.OWN:
                ready = {key for key in ready if key[0] in destination_ids}
            if blocker in (None, "automatic_route_unavailable"):
                waiting_for_platform_route = (
                    bool(ready)
                    and not any(key[0] in destination_ids for key in ready)
                    and any(
                        t.state == "pending" and t.destination_id in destination_ids
                        for t in targets
                    )
                )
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
                for (approval_id, dest_id, _), delivery in deliveries.items()
                if approval_id == schedule.approval_id
                and delivery.started_at is not None
                and (draft.kind is not MaterialKind.OWN or dest_id in destination_ids)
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
            expires_at=external_expires_at(draft.kind, draft.published_at, requeued_at=requeued_at),
            blocker=blocker,
            destinations=targets,
        )
        if waiting_for_platform_route:
            waiting_for_routes.append(
                entry.model_copy(
                    update={
                        "started_at": None,
                        "destinations": [],
                        "blocker": "automatic_route_unavailable",
                    }
                )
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
    return entries, waiting_for_routes


def _space_day(
    day: date,
    entries: list[PlanEntry],
    reservations: dict[UUID, PublicationDaySlot],
    zone: ZoneInfo,
    now: datetime,
) -> None:
    start, end = day_window(day, zone)
    if now >= end:
        return
    flexible: dict[UUID, PlanEntry] = {}
    anchors: set[datetime] = set()
    for item in entries:
        if (
            item.kind is MaterialKind.OWN
            or item.started_at
            or (item.external_plan and item.external_plan.urgent)
        ):
            if fixed := item.started_at or item.scheduled_at:
                anchors.add(fixed)
        elif item.timing in {"scheduled", "forecast"}:
            flexible[item.draft_id] = item
    if flexible.keys() == reservations.keys() and all(
        slot.slot_at not in anchors
        and (slot.slot_until > now or flexible[key].kind is not MaterialKind.DEVELOPMENT)
        for key, slot in reservations.items()
    ):
        for key, slot in reservations.items():
            flexible[key].scheduled_at = as_utc(slot.slot_at)
        return
    internal = [key for key, item in flexible.items() if item.kind is MaterialKind.DEVELOPMENT]
    external = [key for key, item in flexible.items() if item.kind is MaterialKind.EXTERNAL]
    external.sort(
        key=lambda key: (
            -(plan.score or 0) if (plan := flexible[key].external_plan) else 0,
            flexible[key].expires_at or datetime.max.replace(tzinfo=UTC),
            key,
        )
    )
    ordered = interleave(internal, external)
    times = spread(start, end, len(ordered), anchors)
    if times and start < now < end and times[0] + SLOT_GRACE <= now:
        times = spread(now, end, len(ordered), anchors)
    # Материал должен оставаться актуальным при отправке. Сохраняем порядок обеих очередей.
    for index in reversed(range(len(ordered))):
        expiry = flexible[ordered[index]].expires_at
        if expiry and times[index] >= expiry > max(now, start):
            times[: index + 1] = spread(max(now, start), expiry, index + 1, anchors)
    for draft_id, instant in zip(ordered, times, strict=True):
        flexible[draft_id].scheduled_at = instant


def _estimate(
    days: dict[date, PlanDay],
    calendar: _Calendar,
    zone: ZoneInfo,
    entry: PlanEntry,
    *,
    available_at: datetime,
) -> bool:
    available_date = available_at.astimezone(zone).date()
    for local_date in calendar.dates:
        first_slot, end = day_window(local_date, zone)
        earliest = max(available_at, first_slot)
        if local_date < available_date or earliest >= end:
            continue
        if entry.expires_at is not None and earliest >= entry.expires_at:
            entry.blocker = "expires_before_slot"
            return False
        day = days[local_date]
        quota = day.external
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
            else min(
                (t.started_at for t in targets if t.started_at is not None), default=pending_start
            )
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


async def _external_counts(session: AsyncSession, calendar: _Calendar) -> Counter[date]:
    start, end = calendar.boundaries[0], calendar.boundaries[-1]
    external = await session.scalars(
        select(ExternalRelease.started_at).where(
            ExternalRelease.started_at >= start, ExternalRelease.started_at < end
        )
    )
    return Counter(day for instant in external if (day := calendar.day_of(instant)) is not None)


async def _platform_external_starts(
    session: AsyncSession, platform_id: UUID, calendar: _Calendar
) -> Counter[date]:
    attempts = (
        select(
            AutomaticDeliveryAttempt.draft_id,
            AutomaticDeliveryAttempt.destination_id,
            AutomaticDeliveryAttempt.reserved_at.label("started_at"),
        )
        .union_all(
            select(
                ManualDeliveryAttempt.draft_id,
                ManualDeliveryAttempt.destination_id,
                ManualDeliveryAttempt.started_at,
            ).where(ManualDeliveryAttempt.started_at.is_not(None))
        )
        .subquery()
    )
    first = func.min(attempts.c.started_at)
    times = await session.scalars(
        select(first)
        .select_from(attempts)
        .join(Destination, Destination.id == attempts.c.destination_id)
        .join(ExternalRelease, ExternalRelease.draft_id == attempts.c.draft_id)
        .where(Destination.platform_id == platform_id)
        .group_by(attempts.c.draft_id)
        .having(first >= calendar.boundaries[0], first < calendar.boundaries[-1])
    )
    return Counter(day for instant in times if (day := calendar.day_of(instant)) is not None)


async def read_media_plan(
    session: AsyncSession,
    principal: Principal,
    *,
    platform_id: UUID,
    start_date: date | None = None,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
    as_of: datetime | None = None,
    days_to_read: int = _DAYS,
    include_titles: bool = True,
) -> MediaPlan:
    eligible = await plan_platforms(
        session, principal, automatic_adapter_keys, platform_id=platform_id
    )
    if not eligible:
        raise PlatformNotFound("Выберите подключённую площадку с адаптером публикации")
    platform = eligible[0]
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    zone = ZoneInfo(control.editorial_timezone)
    internal_limit = control.development_daily_limit
    now = as_of or utc_now()
    first = start_date or now.astimezone(zone).date()
    calendar = await _read_calendar(session, zone, first, days_to_read)
    start, end = calendar.boundaries[0], calendar.boundaries[-1]
    external_counts = await _external_counts(session, calendar)
    platform_external_counts = await _platform_external_starts(session, platform.id, calendar)
    starts = await session.scalars(
        select(DevelopmentPlatformRelease.started_at).where(
            DevelopmentPlatformRelease.platform_id == platform.id,
            DevelopmentPlatformRelease.started_at >= start,
            DevelopmentPlatformRelease.started_at < end,
        )
    )
    counts = Counter(calendar.day_of(instant) for instant in starts)
    days = {}
    for day_date in calendar.dates:
        days[day_date] = PlanDay(
            date=day_date,
            development=PlanQuota(limit=internal_limit, used=counts[day_date]),
            external=PlanQuota(limit=control.external_daily_limit, used=external_counts[day_date]),
        )
    sources = await active_development_sources(session)
    destination_ids = set(
        await session.scalars(select(Destination.id).where(Destination.platform_id == platform.id))
    )
    entries, unscheduled = await _entries(
        session,
        principal,
        platform=platform,
        destination_ids=destination_ids,
        start=start,
        end=end,
        paused=control.paused,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
        include_titles=include_titles,
    )
    preparing = await session.scalars(
        select(OwnReleaseRequest)
        .join(PublicationSelection, PublicationSelection.draft_id == OwnReleaseRequest.draft_id)
        .where(
            OwnReleaseRequest.approval_id.is_(None),
            PublicationSelection.platform_ids.contains([platform.id]),
            or_(OwnReleaseRequest.scheduled_at.is_(None), OwnReleaseRequest.scheduled_at < end),
        )
    )
    for request in preparing:
        preview = await get_preview(
            session,
            principal,
            request.draft_id,
            lock_source_policy=False,
            lock_draft=False,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
        )
        if preview.own_release is None:
            continue
        entry = PlanEntry(
            draft_id=request.draft_id,
            kind=MaterialKind.OWN,
            approval_id=None,
            scheduled_at=_instant(request.scheduled_at),
            blocker="preparing_texts",
            destinations=[
                _destination(target, _Delivery("pending"), {})
                for target in preview.targets
                if target.platform_id == platform.id
            ],
        )
        if entry.scheduled_at is None:
            unscheduled.append(entry)
        else:
            entries.append((entry, None))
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
                    Draft.deleted_at.is_(None),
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
    for waiting in unscheduled:
        if reservation := ranked.get(waiting.draft_id):
            waiting.external_plan = ExternalPlanView.model_validate(reservation)
    development: dict[UUID, PlanEntry] = {}
    external = []
    unresolved_at: datetime | None = None
    for entry, scheduled_start in entries:
        if entry.kind is MaterialKind.DEVELOPMENT and entry.source_published_at is not None:
            if any(t.state in {"reserved", "unknown", "absent"} for t in entry.destinations):
                unresolved_at = min(
                    unresolved_at or entry.source_published_at, entry.source_published_at
                )
        reservation = ranked.get(entry.draft_id)
        if reservation is not None:
            entry.external_plan = ExternalPlanView.model_validate(reservation).model_copy(
                update={"started": entry.started_at is not None}
            )
            if entry.started_at is None:
                if entry.expires_at is not None and entry.expires_at <= now:
                    continue
                if reservation.slot_until is not None and reservation.slot_until > now:
                    entry.scheduled_at = _instant(reservation.slot_at)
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

    candidates: dict[UUID, list[PendingDevelopmentNews]] = defaultdict(list)
    if development and development_history_ready(sources):
        async for news in pending_development_news(
            session, principal, sources, platform_id=platform.id
        ):
            candidates[news.revision_id].append(news)
    released = (
        set(
            await session.scalars(
                select(DevelopmentRelease.draft_id).where(
                    DevelopmentRelease.draft_id.in_(development.keys())
                )
            )
        )
        if development
        else set()
    )
    revisions_in_plan = {entry.source_revision_id for entry in development.values()}
    importing_sources = [source.id for source in sources if source.initial_completed_at is None]
    importing_revisions = (
        set(
            await session.scalars(
                select(SourceRevision.id).where(
                    SourceRevision.source_id.in_(importing_sources),
                    SourceRevision.id.in_(revisions_in_plan),
                )
            )
        )
        if importing_sources
        else set()
    )
    revision_keys = {
        row.id: (row.source_external_id, row.external_id, row.id)
        for row in await session.execute(
            select(
                SourceRevision.id, SourceRevision.source_external_id, SourceRevision.external_id
            ).where(SourceRevision.id.in_(set(candidates) | revisions_in_plan))
        )
    }
    # Готовую историю сохраняем при изменении ченджлога и при отключении источника.
    archive = [entry for entry in development.values() if entry.draft_id in released]
    sequence: list[tuple[datetime, UUID, PlanEntry | None]] = [
        (entry.source_published_at, entry.source_revision_id, entry)
        for entry in archive
        if entry.source_published_at and entry.source_revision_id
    ]
    pending_ids = set()
    for group in candidates.values():
        news = group[0]
        candidate = next(
            (development[n.draft_id] for n in group if n.draft_id in development), None
        )
        sequence.append((news.published_at, news.revision_id, candidate))
        if candidate:
            pending_ids.add(candidate.draft_id)
    head_blocked = False
    for when, _, candidate in sorted(sequence, key=lambda row: (row[0], revision_keys[row[1]])):
        if candidate is None:
            head_blocked = True
            continue
        if candidate.blocker is None and unresolved_at is not None and unresolved_at < when:
            candidate.blocker = "development_head_pending"
        if head_blocked and candidate.blocker is None:
            candidate.blocker = "development_head_pending"
        if candidate.blocker is None:
            for day_date in calendar.dates:
                _, boundary = day_window(day_date, zone)
                quota = days[day_date].development
                if boundary <= max(now, when) or quota.forecast + quota.used >= quota.limit:
                    continue
                quota.forecast += 1
                candidate.timing = "forecast"
                days[day_date].entries.append(candidate)
                break
            else:
                candidate.blocker = "quota_unavailable"
        if candidate.blocker:
            head_blocked = True
            unscheduled.append(candidate)
    for entry in development.values():
        if entry.draft_id in released or entry.draft_id in pending_ids:
            continue
        entry.blocker = entry.blocker or (
            "development_import_pending"
            if entry.source_revision_id in importing_revisions
            else "source_not_current"
        )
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
    # Сначала распределяем общие места внешней очереди. Иначе одна и та же квота
    # дала бы свободное место каждой площадке при отдельном открытии календаря.
    selected = set(
        await session.scalars(
            select(PublicationSelection.draft_id).where(
                PublicationSelection.platform_ids.contains([platform.id])
            )
        )
    )

    def for_platform(items: list[PlanEntry]) -> Iterator[PlanEntry]:
        for item in items:
            targets = [
                target for target in item.destinations if target.destination_id in destination_ids
            ]
            if (
                item.kind is not MaterialKind.DEVELOPMENT
                and not targets
                and (item.destinations or item.draft_id not in selected)
            ):
                continue
            fields: dict[str, object] = {"destinations": targets}
            if item.timing == "started" and targets:
                fields["started_at"] = min(
                    (target.started_at for target in targets if target.started_at), default=None
                )
                if fields["started_at"] is None:
                    fields["timing"] = None
                    if item.external_plan is not None:
                        fields["external_plan"] = item.external_plan.model_copy(
                            update={"started": False}
                        )
            yield item.model_copy(update=fields)

    elsewhere = {
        entry.draft_id
        for entry, _ in entries
        if entry.kind is MaterialKind.EXTERNAL and entry.started_at is not None
    }
    waiting_entries = list(for_platform(unscheduled))
    unscheduled = []
    saved = await saved_slots(session, platform.id, first, calendar.dates[-1])
    reservations: dict[date, dict[UUID, PublicationDaySlot]] = defaultdict(dict)
    for (reserved_day, draft_id), slot in saved.items():
        if slot.started_at is None:
            reservations[reserved_day][draft_id] = slot
    for day in days.values():
        scoped = list(for_platform(day.entries))
        day.entries = [entry for entry in scoped if entry.timing is not None]
        waiting_entries.extend(entry for entry in scoped if entry.timing is None)
    for entry in waiting_entries:
        if (
            entry.draft_id in elsewhere
            and entry.blocker is None
            and entry.started_at is None
            and any(t.state == "pending" for t in entry.destinations)
        ):
            # На другой площадке пост уже занял место в общей квоте.
            for day in days.values():
                begin, end_of_day = day_window(day.date, zone)
                if max(now, begin) < min(end_of_day, entry.expires_at or end_of_day):
                    entry.timing = "forecast"
                    day.entries.append(entry)
                    break
            else:
                unscheduled.append(entry)
        else:
            unscheduled.append(entry)
    for day in days.values():
        dated = day.entries
        _space_day(day.date, dated, reservations[day.date], zone, now)
        day.entries = sorted(
            dated,
            key=lambda entry: (
                entry.started_at or entry.scheduled_at or datetime.max.replace(tzinfo=UTC)
            ),
        )
        day.external.forecast = len(
            {
                item.draft_id
                for item in day.entries
                if item.kind is MaterialKind.EXTERNAL and item.timing in {"forecast", "scheduled"}
            }
        )
        day.external.used = platform_external_counts[day.date]
    if include_titles:
        visible = [
            entry
            for entry in chain(
                unscheduled, chain.from_iterable(day.entries for day in days.values())
            )
            if entry.blocker not in {"source_unavailable", "source_not_current"}
        ]
        titles = await current_original_titles(session, {entry.draft_id for entry in visible})
        for entry in visible:
            entry.title = titles.get(entry.draft_id)
    return MediaPlan(
        platform=platform,
        waiting_for_retry=await pending_retry_count(session, platform.id),
        timezone=control.editorial_timezone,
        as_of=now,
        paused=control.paused,
        days=list(days.values()),
        unscheduled=unscheduled,
    )


async def book_day_slots(
    session: AsyncSession,
    now: datetime,
    adapter_keys: Set[str],
    adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> None:
    """Закрепить время из календаря площадки перед постановкой задач отправки."""
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    zone = ZoneInfo(control.editorial_timezone)
    day = now.astimezone(zone).date()
    _, end = day_window(day, zone)
    if control.paused or now >= end or not adapter_keys:
        return
    scheduled = (
        select(PublicationSchedule.draft_id)
        .join(Draft)
        .where(
            Draft.kind != MaterialKind.OWN, Draft.archived_at.is_(None), Draft.deleted_at.is_(None)
        )
        .exists()
    )
    ranked = (
        select(ExternalPublicationPlan.draft_id)
        .where(ExternalPublicationPlan.slot_until > now, ~ExternalPublicationPlan.urgent)
        .exists()
    )
    if not await session.scalar(select(scheduled | ranked)):
        return
    editor = await session.scalar(
        select(Actor)
        .join(ActorRole)
        .where(Actor.enabled, ActorRole.role.in_(EDITOR_ROLES))
        .order_by(Actor.id)
        .limit(1)
    )
    if editor is None:
        return
    principal = await principal_for_actor(session, editor)
    # Параллельные тики не должны менять одно и то же расписание.
    await session.execute(select(func.pg_advisory_xact_lock(PUBLICATION_PLAN_LOCK)))
    windows: dict[UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
    prepared: set[UUID] = set()
    for platform in await plan_platforms(session, principal, adapter_keys):
        plan = await read_media_plan(
            session,
            principal,
            platform_id=platform.id,
            as_of=now,
            days_to_read=1,
            include_titles=False,
            automatic_adapter_keys=adapter_keys,
            automatic_adapters=adapters,
        )
        # У новой площадки первая новость может ждать сокращения ещё до первого слота.
        waiting = next(
            (
                entry
                for entry in plan.unscheduled
                if entry.kind is MaterialKind.DEVELOPMENT
                and entry.blocker == "automatic_route_unavailable"
                and entry.approval_id is not None
            ),
            None,
        )
        if waiting and waiting.draft_id not in prepared:
            preview = await get_preview(
                session,
                principal,
                waiting.draft_id,
                lock_source_policy=False,
                lock_draft=False,
                automatic_adapter_keys=adapter_keys,
                automatic_adapters=adapters,
            )
            await queue_overlong_texts(session, preview)
            prepared.add(waiting.draft_id)
        saved = await saved_slots(session, platform.id, day, day, lock=True)
        regular = [
            e
            for e in plan.days[0].entries
            if e.kind != MaterialKind.OWN
            and e.timing in {"forecast", "scheduled"}
            and e.scheduled_at
            and not (e.external_plan and e.external_plan.urgent)
        ]
        departures = sorted(
            {item.scheduled_at for item in plan.days[0].entries if item.scheduled_at} | {end}
        )
        for entry in regular:
            assert entry.scheduled_at is not None
            instant = entry.scheduled_at
            next_time = departures[bisect_right(departures, instant)] if instant < end else end
            until = min(instant + SLOT_GRACE, next_time, entry.expires_at or end)
            if until <= instant:
                continue
            key = (day, entry.draft_id)
            slot = saved.pop(key, None)
            if slot is None:
                slot = PublicationDaySlot(
                    platform_id=platform.id,
                    day=day,
                    draft_id=entry.draft_id,
                    slot_at=instant,
                    slot_until=until,
                )
                session.add(slot)
            elif slot.started_at is None:
                slot.slot_at, slot.slot_until = instant, until
            if entry.external_plan:
                windows[entry.draft_id].append((slot.slot_at, slot.slot_until))
        for slot in saved.values():
            if slot.started_at is None:
                await session.delete(slot)
    if windows:
        reservations = await session.scalars(
            select(ExternalPublicationPlan)
            .outerjoin(
                ExternalRelease, ExternalRelease.draft_id == ExternalPublicationPlan.draft_id
            )
            .where(
                ExternalPublicationPlan.draft_id.in_(windows.keys()),
                ExternalRelease.draft_id.is_(None),
                ExternalPublicationPlan.slot_at.is_not(None),
                ~ExternalPublicationPlan.urgent,
            )
        )
        for reservation in reservations:
            intervals = windows[reservation.draft_id]
            reservation.slot_at = min(start for start, _ in intervals)
            reservation.slot_until = max(end for _, end in intervals)
    await session.flush()
