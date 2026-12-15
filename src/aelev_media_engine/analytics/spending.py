"""Расходы по месяцу начала запроса. Для сумм используем микродоллары США."""

from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.ai.budget import AiUsage, AiUsageState, _month_bounds
from aelev_media_engine.pagination import ReportTotal, count_rows

type SpendingGroup = Literal["model", "day", "call"]


class SpendingLine(BaseModel):
    task: str
    model: str
    prompt_version: str
    day: date | None = None
    started_at: datetime | None = None
    status: str | None = None
    calls: int
    input_tokens: int
    output_tokens: int
    actual_microusd: int
    reserved_microusd: int
    pending: int
    cancelled: int
    unpriced: int


async def spending_lines(
    session: AsyncSession,
    on: date,
    group_by: SpendingGroup,
    model: str | None,
    task: str | None,
    limit: int,
    offset: int,
    report_total: ReportTotal | None,
) -> list[SpendingLine]:
    start, end = _month_bounds(datetime(on.year, on.month, 1, tzinfo=UTC))
    a = AiUsage
    pending = a.status == AiUsageState.RESERVED
    cancelled = a.status == AiUsageState.CANCELLED
    query = (
        select(
            a.task,
            a.model,
            a.prompt_version,
            func.count().label("calls"),
            func.coalesce(func.sum(a.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(a.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(a.actual_microusd), 0).label("actual_microusd"),
            func.coalesce(func.sum(a.maximum_microusd).filter(pending), 0).label(
                "reserved_microusd"
            ),
            func.count().filter(pending).label("pending"),
            func.count().filter(cancelled).label("cancelled"),
            func.count().filter(~cancelled, a.maximum_microusd.is_(None)).label("unpriced"),
        )
        .where(a.reserved_at >= start, a.reserved_at < end)
        .group_by(a.task, a.model, a.prompt_version)
    )
    if task:
        query = query.where(a.task.icontains(task, autoescape=True))
    if model:
        query = query.where(a.model.icontains(model, autoescape=True))
    if group_by == "day":
        day = cast(func.timezone("UTC", a.reserved_at), Date).label("day")
        query = query.add_columns(day).group_by(day).order_by(day.desc())
    if group_by == "call":
        query = (
            query.add_columns(a.reserved_at.label("started_at"), a.status)
            .group_by(a.id)
            .order_by(a.reserved_at.desc(), a.id)
        )
    if report_total:
        report_total(await count_rows(session, query))
    rows = await session.execute(
        query.order_by(a.task, a.model, a.prompt_version).offset(offset).limit(limit)
    )
    return [SpendingLine.model_validate(row) for row in rows.mappings()]
