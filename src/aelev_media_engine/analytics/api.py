from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.analytics.attribution import snapshot_metrics
from aelev_media_engine.analytics.contracts import Metric, Reading
from aelev_media_engine.analytics.models import AnalyticsPublication, MetricSnapshot
from aelev_media_engine.analytics.reports import (
    AnalyticsReport,
    ReportDimension,
    ReportPeriod,
    read_report,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]


class PublicationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt_id: UUID
    draft_id: UUID
    approval_id: UUID
    platform_id: UUID
    platform_name: str
    language: Language
    title: str | None
    topic: str | None
    tags: list[str]
    source_url: str | None
    adapter_key: str
    provider_post_id: str | None
    confirmed_at: datetime


class SnapshotView(BaseModel):
    collection_id: UUID
    measured_at: datetime
    collected_at: datetime
    source: str
    schema_version: int
    metrics: dict[Metric, Reading]
    click_url: str | None


class PublicationMissing(LookupError):
    pass


async def read_publications(
    session: AsyncSession, principal: Principal, *, limit: int, offset: int
) -> list[PublicationView]:
    authorize(principal, Action.VIEW_REPORTS)
    rows = await session.scalars(
        select(AnalyticsPublication)
        .order_by(AnalyticsPublication.confirmed_at.desc(), AnalyticsPublication.attempt_id)
        .offset(offset)
        .limit(limit)
    )
    return [PublicationView.model_validate(row) for row in rows]


async def read_publication(
    session: AsyncSession, principal: Principal, attempt_id: UUID
) -> PublicationView:
    authorize(principal, Action.VIEW_REPORTS)
    row = await session.get(AnalyticsPublication, attempt_id)
    if row is None:
        raise PublicationMissing("Публикация не найдена")
    return PublicationView.model_validate(row)


async def read_snapshots(
    session: AsyncSession,
    principal: Principal,
    attempt_id: UUID,
    *,
    limit: int,
    offset: int,
) -> list[SnapshotView]:
    publication = await read_publication(session, principal, attempt_id)
    rows = await session.scalars(
        select(MetricSnapshot)
        .where(
            MetricSnapshot.attempt_id == attempt_id,
            MetricSnapshot.measured_at >= publication.confirmed_at,
        )
        .order_by(MetricSnapshot.measured_at.desc(), MetricSnapshot.collection_id)
        .offset(offset)
        .limit(limit)
    )
    items = []
    for row in rows:
        metrics, click_url = snapshot_metrics(row, publication.source_url)
        items.append(
            SnapshotView(
                collection_id=row.collection_id,
                measured_at=row.measured_at,
                collected_at=row.collected_at,
                source=row.source,
                schema_version=row.schema_version,
                metrics=metrics,
                click_url=click_url,
            )
        )
    return items


def build_analytics_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])

    @asynccontextmanager
    async def viewer(
        request: Request, bearer: BearerCredentials
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=False
                )
                authorize(principal, Action.VIEW_REPORTS)
                yield session, principal
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except PublicationMissing as error:
            raise HTTPException(404, str(error)) from None

    @router.get("/publications", summary="Посмотреть историю публикаций")
    async def publications(
        request: Request, bearer: BearerCredentials, limit: PageSize = 30, offset: PageOffset = 0
    ) -> list[PublicationView]:
        async with viewer(request, bearer) as (session, principal):
            return await read_publications(session, principal, limit=limit, offset=offset)

    @router.get("/publications/{attempt_id:uuid}/snapshots", summary="Посмотреть снимки метрик")
    async def snapshots(
        request: Request,
        bearer: BearerCredentials,
        attempt_id: UUID,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[SnapshotView]:
        async with viewer(request, bearer) as (session, principal):
            return await read_snapshots(session, principal, attempt_id, limit=limit, offset=offset)

    @router.get("/reports", summary="Сформировать отчёт за неделю или месяц")
    async def report(
        request: Request,
        bearer: BearerCredentials,
        period: ReportPeriod = ReportPeriod.WEEK,
        group_by: ReportDimension = ReportDimension.TOPIC,
        on: Annotated[date | None, Query(description="Дата внутри периода отчёта.")] = None,
    ) -> AnalyticsReport:
        async with viewer(request, bearer) as (session, principal):
            try:
                return await read_report(
                    session, principal, period=period, group_by=group_by, on=on
                )
            except OverflowError:
                raise HTTPException(422, "Укажите дату внутри поддерживаемого периода") from None

    return router
