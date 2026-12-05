import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.analytics.attribution import publication_clicks
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsProvider,
    MetricsUnavailable,
    PublicationProof,
    Reading,
    Unavailable,
)
from aelev_media_engine.analytics.history import materialize_publication
from aelev_media_engine.analytics.models import MetricSnapshot
from aelev_media_engine.jobs import Lease, as_utc, lock_current_lease, utc_now
from aelev_media_engine.worker import LostLease

_PROVIDER_TIMEOUT = 10.0


class InvalidMetricObservation(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Collected:
    source: str
    schema_version: int
    collected_at: datetime
    measured_at: datetime
    readings: dict[Metric, Reading]
    click_url: str | None = None


async def _measure(
    provider: MetricsProvider | None,
    published: PublicationProof,
    now: datetime | None,
    *,
    timeout: float,
) -> _Collected:
    if provider is None:
        reason = Unavailable.UNSUPPORTED
    else:
        try:
            async with asyncio.timeout(timeout):
                result = await provider.read_metrics(published)
        except (OSError, TimeoutError):
            reason = Unavailable.TEMPORARILY_UNAVAILABLE
        except MetricsUnavailable as error:
            reason = error.reason
        else:
            collected_at = as_utc(now if now is not None else utc_now())
            measured_at = as_utc(result.measured_at)
            if (
                result.provider_reference != published.provider_reference
                or result.provider_post_id != published.provider_post_id
                or result.destination_url != published.destination_url
            ):
                raise InvalidMetricObservation("Результат относится к другой публикации")
            if not published.confirmed_at <= measured_at <= collected_at:
                raise InvalidMetricObservation(
                    "Время замера выходит за время подтверждения и сбора"
                )
            readings = {
                name: result.metrics.get(name, Reading(reason=Unavailable.NOT_REPORTED))
                for name in Metric
            }
            readings[Metric.CLICKS], click_url = publication_clicks(result, published)
            return _Collected(
                result.source, result.schema_version, collected_at, measured_at, readings, click_url
            )
    collected_at = as_utc(now if now is not None else utc_now())
    if collected_at < published.confirmed_at:
        raise InvalidMetricObservation("Сбор метрик предшествует подтверждению публикации")
    return _Collected(
        source="collection",
        schema_version=1,
        collected_at=collected_at,
        measured_at=collected_at,
        readings={name: Reading(reason=reason) for name in Metric},
    )


async def collect_snapshot(
    sessions: async_sessionmaker[AsyncSession],
    attempt_id: UUID,
    collection_id: UUID,
    providers: Mapping[str, MetricsProvider],
    *,
    now: datetime | None = None,
    lease: Lease | None = None,
) -> MetricSnapshot:
    digest = sha256(b"analytics.collect_metrics:" + attempt_id.bytes + collection_id.bytes)
    lock_id = int.from_bytes(digest.digest()[:8], signed=True)
    async with sessions.begin() as session:
        # Блокировка действует для одного снимка до конца транзакции.
        await session.execute(select(func.pg_advisory_xact_lock(lock_id)))
        saved = await session.get(MetricSnapshot, (attempt_id, collection_id))
        if saved is not None:
            return saved
        publication, proof = await materialize_publication(session, attempt_id)
        provider = providers.get(publication.adapter_key)

        timeout = _PROVIDER_TIMEOUT
        if lease is not None:
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
            timeout = min(timeout, (lease.expires_at - utc_now()).total_seconds())
            if timeout <= 0:
                raise LostLease
        snapshot = await _measure(provider, proof, now, timeout=timeout)
        if lease is not None and lease.expires_at <= utc_now():
            raise LostLease

        await session.execute(
            insert(MetricSnapshot)
            .values(
                attempt_id=attempt_id,
                collection_id=collection_id,
                collected_at=snapshot.collected_at,
                measured_at=snapshot.measured_at,
                source=snapshot.source,
                schema_version=snapshot.schema_version,
                metrics={
                    name.value: reading.model_dump(mode="json")
                    for name, reading in snapshot.readings.items()
                },
                click_url=snapshot.click_url,
            )
            .on_conflict_do_nothing(
                index_elements=[MetricSnapshot.attempt_id, MetricSnapshot.collection_id]
            )
        )
        return await session.get_one(MetricSnapshot, (attempt_id, collection_id))
