"""Время обычных выпусков в календаре одной площадки."""

from datetime import UTC, date, datetime, time, timedelta
from heapq import heapify, heappop, heappush
from itertools import pairwise
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from aelev_media_engine.publication.models import PublicationDaySlot

PUBLICATION_PLAN_LOCK = 205_112_155_807
WINDOW_START = time(8)
WINDOW_END = time(20)
SLOT_GRACE = timedelta(minutes=30)


def day_window(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    return (
        datetime.combine(day, WINDOW_START, zone).astimezone(UTC),
        datetime.combine(day, WINDOW_END, zone).astimezone(UTC),
    )


def spread(start: datetime, end: datetime, count: int, anchors: set[datetime]) -> list[datetime]:
    """Распределить новые посты в промежутках между закреплёнными выпусками."""
    if count == 0 or start >= end:
        return []
    anchors_inside = sorted(t for t in anchors if start <= t < end)
    if not anchors_inside:
        return [start + (end - start) * ((i + 0.5) / count) for i in range(count)]
    boundaries = [start, *anchors_inside, end]
    gaps = [(a, b) for a, b in pairwise(boundaries) if a < b]
    # На краю окна оставляем половину обычного интервала. Внутри учитываем оба соседних поста.
    weights = [0.5 if (a == start and a not in anchors) or b == end else 1.0 for a, b in gaps]
    assigned = [0] * len(gaps)
    scores = [
        (-(b - a).total_seconds() / (1 + w), i)
        for i, ((a, b), w) in enumerate(zip(gaps, weights, strict=True))
    ]
    heapify(scores)
    for _ in range(count):
        _, i = heappop(scores)
        assigned[i] += 1
        a, b = gaps[i]
        heappush(scores, (-(b - a).total_seconds() / (assigned[i] + 1 + weights[i]), i))
    result: list[datetime] = []
    for (a, b), w, n in zip(gaps, weights, assigned, strict=True):
        offset = 0.5 if a == start and a not in anchors else 1.0
        result.extend(a + (b - a) * ((j + offset) / (n + w)) for j in range(n))
    return result


def interleave(internal: list[UUID], external: list[UUID]) -> list[UUID]:
    total = len(internal) + len(external)
    result = []
    i = j = 0
    for step in range(1, total + 1):
        if (step * len(internal) + total // 2) // total > i:
            result.append(internal[i])
            i += 1
        else:
            result.append(external[j])
            j += 1
    return result


async def saved_slots(
    session: AsyncSession, platform_id: UUID, first: date, last: date, *, lock: bool = False
) -> dict[tuple[date, UUID], PublicationDaySlot]:
    query = select(PublicationDaySlot).where(
        PublicationDaySlot.platform_id == platform_id, PublicationDaySlot.day.between(first, last)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    rows = await session.scalars(query)
    return {(row.day, row.draft_id): row for row in rows}


def platform_slot_due(
    draft_id: UUID | InstrumentedAttribute[UUID],
    platform_id: UUID | InstrumentedAttribute[UUID],
    now: datetime,
) -> ColumnElement[bool]:
    return (
        select(PublicationDaySlot.draft_id)
        .where(
            PublicationDaySlot.platform_id == platform_id,
            PublicationDaySlot.draft_id == draft_id,
            (PublicationDaySlot.started_at.is_not(None))
            | ((PublicationDaySlot.slot_at <= now) & (PublicationDaySlot.slot_until > now)),
        )
        .exists()
    )
