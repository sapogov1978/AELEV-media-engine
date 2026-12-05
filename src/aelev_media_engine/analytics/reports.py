from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.analytics.attribution import snapshot_metrics
from aelev_media_engine.analytics.contracts import Metric, Reading, Unavailable
from aelev_media_engine.analytics.models import AnalyticsPublication, MetricSnapshot
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.external_quota import editorial_midnight
from aelev_media_engine.publication.models import DELIVERY_CONTROL_ID, PublicationDeliveryControl
from aelev_media_engine.security.access import Action, Principal, authorize


class ReportPeriod(StrEnum):
    WEEK = "week"
    MONTH = "month"


class ReportDimension(StrEnum):
    TOPIC = "topic"
    LANGUAGE = "language"
    PLATFORM = "platform"
    PUBLICATION = "publication"


class ComparableTotal(BaseModel):
    basis: str
    source: str
    schema_version: int
    value: int
    deliveries: int


class MetricCoverage(BaseModel):
    available: int
    unavailable: int
    reasons: dict[str, int]
    totals: list[ComparableTotal]


class ComparableRate(BaseModel):
    basis: str
    source: str
    schema_version: int
    numerator: int
    denominator: int
    deliveries: int
    ratio: float


class ReportGroup(BaseModel):
    key: str | None
    label: str
    publications: int
    deliveries: int
    metrics: dict[Metric, MetricCoverage]
    ctr: list[ComparableRate]
    engagement: list[ComparableRate]


class AnalyticsReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: int = 1
    period: ReportPeriod
    group_by: ReportDimension
    timezone: str
    from_date: date
    until_date: date
    as_of: datetime
    groups: list[ReportGroup]


type _Row = tuple[AnalyticsPublication, MetricSnapshot | None]
type _Comparable = tuple[str, str, int]


def _bounds(on: date, period: ReportPeriod) -> tuple[date, date]:
    if period is ReportPeriod.WEEK:
        start = on - timedelta(days=on.weekday())
        return start, start + timedelta(days=7)
    start = on.replace(day=1)
    next_month = (start + timedelta(days=32)).replace(day=1)
    return start, next_month


def _group_key(row: AnalyticsPublication, dimension: ReportDimension) -> tuple[str | None, str]:
    match dimension:
        case ReportDimension.TOPIC:
            return row.topic, row.topic if row.topic is not None else "Без темы"
        case ReportDimension.LANGUAGE:
            return row.language.value, row.language.value
        case ReportDimension.PLATFORM:
            return str(row.platform_id), row.platform_name
        case ReportDimension.PUBLICATION:
            return str(row.draft_id), row.title or str(row.draft_id)


def _cover(
    rows: list[tuple[MetricSnapshot | None, dict[Metric, Reading]]], metric: Metric
) -> MetricCoverage:
    reasons: Counter[str] = Counter()
    totals: dict[_Comparable, tuple[int, int]] = {}
    for snapshot, readings in rows:
        if snapshot is None:
            reasons["not_collected"] += 1
            continue
        reading = readings.get(metric)
        if reading is None:
            reasons[Unavailable.NOT_REPORTED.value] += 1
        elif reading.value is None:
            assert reading.reason is not None
            reasons[reading.reason.value] += 1
        else:
            assert reading.basis is not None
            key = (reading.basis, snapshot.source, snapshot.schema_version)
            total, deliveries = totals.get(key, (0, 0))
            totals[key] = (total + reading.value, deliveries + 1)
    unavailable = reasons.total()
    return MetricCoverage(
        available=len(rows) - unavailable,
        unavailable=unavailable,
        reasons=dict(sorted(reasons.items())),
        totals=[
            ComparableTotal(
                basis=basis, source=source, schema_version=version, value=total, deliveries=count
            )
            for (basis, source, version), (total, count) in sorted(totals.items())
        ],
    )


def _rates(
    rows: list[tuple[MetricSnapshot | None, dict[Metric, Reading]]], numerator: tuple[Metric, ...]
) -> list[ComparableRate]:
    combined: dict[_Comparable, tuple[int, int, int]] = {}
    for snapshot, readings in rows:
        if snapshot is None:
            continue
        views = readings.get(Metric.IMPRESSIONS)
        if views is None or views.value is None or views.value <= 0 or views.basis is None:
            continue
        values: list[int] = []
        for metric in numerator:
            reading = readings.get(metric)
            if reading is None or reading.value is None or reading.basis != views.basis:
                break
            values.append(reading.value)
        if len(values) == len(numerator):
            key = (views.basis, snapshot.source, snapshot.schema_version)
            up, down, count = combined.get(key, (0, 0, 0))
            combined[key] = (up + sum(values), down + views.value, count + 1)
    return [
        ComparableRate(
            basis=basis,
            source=source,
            schema_version=version,
            numerator=up,
            denominator=down,
            deliveries=count,
            ratio=up / down,
        )
        for (basis, source, version), (up, down, count) in sorted(combined.items())
    ]


def _group(rows: list[_Row], key: str | None, label: str) -> ReportGroup:
    samples = [
        (snapshot, snapshot_metrics(snapshot, publication.source_url)[0] if snapshot else {})
        for publication, snapshot in rows
    ]
    return ReportGroup(
        key=key,
        label=label,
        publications=len({publication.draft_id for publication, _ in rows}),
        deliveries=len(rows),
        metrics={metric: _cover(samples, metric) for metric in Metric},
        ctr=_rates(samples, (Metric.CLICKS,)),
        engagement=_rates(samples, (Metric.REACTIONS, Metric.COMMENTS, Metric.SHARES)),
    )


async def read_report(
    session: AsyncSession,
    principal: Principal,
    *,
    period: ReportPeriod,
    group_by: ReportDimension,
    on: date | None = None,
    now: datetime | None = None,
) -> AnalyticsReport:
    authorize(principal, Action.VIEW_REPORTS)
    as_of = as_utc(now if now is not None else utc_now())
    settings = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    zone = settings.editorial_timezone
    first, until = _bounds(on or as_of.astimezone(ZoneInfo(zone)).date(), period)
    start, end = (
        await session.execute(
            select(editorial_midnight(zone, first), editorial_midnight(zone, until))
        )
    ).one()
    sample = (
        select(MetricSnapshot)
        .where(
            MetricSnapshot.attempt_id == AnalyticsPublication.attempt_id,
            MetricSnapshot.measured_at >= AnalyticsPublication.confirmed_at,
            MetricSnapshot.measured_at < end,
            MetricSnapshot.collected_at <= as_of,
        )
        .order_by(
            MetricSnapshot.measured_at.desc(),
            MetricSnapshot.collected_at.desc(),
            MetricSnapshot.collection_id.desc(),
        )
        .limit(1)
        .correlate(AnalyticsPublication)
        .lateral("latest_metrics")
    )
    snapshot = aliased(MetricSnapshot, sample)
    rows = await session.execute(
        select(AnalyticsPublication, snapshot)
        .outerjoin(sample, true())
        .where(
            AnalyticsPublication.confirmed_at >= start,
            AnalyticsPublication.confirmed_at < end,
            AnalyticsPublication.confirmed_at <= as_of,
        )
        .order_by(AnalyticsPublication.confirmed_at, AnalyticsPublication.attempt_id)
    )
    buckets: dict[str | None, list[_Row]] = defaultdict(list)
    labels: dict[str | None, str] = {}
    for publication, measurement in rows.tuples():
        key, label = _group_key(publication, group_by)
        buckets[key].append((publication, measurement))
        labels[key] = label
    groups = [_group(group, key, labels[key]) for key, group in buckets.items()]
    groups.sort(key=lambda group: (group.label, group.key or ""))
    return AnalyticsReport(
        period=period,
        group_by=group_by,
        timezone=zone,
        from_date=first,
        until_date=until,
        as_of=as_of,
        groups=groups,
    )
