import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from test_analytics_collection import _Provider
from test_analytics_collection import confirmed_attempt as confirmed_attempt
from test_publication_targets import PUBLICATION_FIXTURE_KEY, Sessions
from test_publication_targets import publication_client as publication_client

from aelev_media_engine.analytics.collection import collect_snapshot
from aelev_media_engine.analytics.contracts import ProviderSnapshot, PublicationProof
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND, build_metrics_handler
from aelev_media_engine.analytics.models import MetricSnapshot
from aelev_media_engine.jobs import Lease, claim_next, enqueue, utc_now
from aelev_media_engine.worker import LostLease


class _InFlightProvider(_Provider):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.duplicate = asyncio.Event()
        self.release = asyncio.Event()

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        result = await super().read_metrics(published)
        self.started.set()
        if len(self.calls) > 1:
            self.duplicate.set()
        await self.release.wait()
        return result


@pytest.mark.postgres
async def test_concurrent_collection_invokes_metrics_provider_once(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    provider = _InFlightProvider()
    providers = {PUBLICATION_FIXTURE_KEY: provider}
    collection_id = uuid4()
    first = asyncio.create_task(
        collect_snapshot(database_sessions, confirmed_attempt, collection_id, providers)
    )
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    second = asyncio.create_task(
        collect_snapshot(database_sessions, confirmed_attempt, collection_id, providers)
    )
    try:
        await asyncio.wait_for(provider.duplicate.wait(), timeout=1)
    except TimeoutError:
        pass
    finally:
        provider.release.set()
    initial, repeated = await asyncio.gather(first, second)
    assert initial.collection_id == repeated.collection_id == collection_id
    assert initial.metrics == repeated.metrics and len(provider.calls) == 1
    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 1


@pytest.mark.postgres
async def test_stale_collection_lease_does_not_call_provider(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    now = utc_now()
    past = now - timedelta(minutes=2)
    async with database_sessions.begin() as session:
        await enqueue(
            session,
            kind=METRICS_COLLECTION_KIND,
            idempotency_key=str(confirmed_attempt),
            payload={"attempt_id": str(confirmed_attempt)},
            now=past,
        )
        stale = await claim_next(
            session, now=past, lease_for=timedelta(minutes=1), kinds=(METRICS_COLLECTION_KIND,)
        )
        assert isinstance(stale, Lease)
    async with database_sessions.begin() as session:
        active = await claim_next(
            session, now=now, lease_for=timedelta(minutes=1), kinds=(METRICS_COLLECTION_KIND,)
        )
        assert isinstance(active, Lease)
        assert active.job_id == stale.job_id and active.token != stale.token
    provider = _Provider()
    handler = build_metrics_handler({PUBLICATION_FIXTURE_KEY: provider})
    with pytest.raises(LostLease):
        await handler.prepare(database_sessions, stale)
    assert provider.calls == []
    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 0
    await handler.prepare(database_sessions, active)
    assert len(provider.calls) == 1
    async with database_sessions() as session:
        assert await session.get(MetricSnapshot, (confirmed_attempt, active.job_id)) is not None
