from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import case, func, literal, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.budget import AiUsage, AiUsageState, _month_bounds
from aelev_media_engine.ai.settings import OpenAISettings, microusd
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND, BackupJobSettings
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.control_route_models import ControlAttempt
from aelev_media_engine.security.access import Action, AuthorizationError, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session

_JOB_KINDS = (
    "system.database_probe",
    "sources.refresh",
    "sources.prepare_revision",
    "editorial.development_news",
    "editorial.selection",
    "editorial.translate",
    "editorial.fact_check",
    "publication.automatic_delivery",
    "publication.control_delivery",
    "analytics.collect_metrics",
    "editorial.bot_digest",
    BACKUP_JOB_KIND,
)
_DELIVERY_KINDS = ("automatic", "control")
_UNCONFIRMED_STATES = ("accepted", "unknown", "reserved")


def _gauge(name: str, description: str, values: Iterable[tuple[str, int | float]]) -> list[str]:
    return [
        f"# HELP {name} {description}",
        f"# TYPE {name} gauge",
        *(f"{name}{labels} {value}" for labels, value in values),
    ]


async def _queue_metrics(session: AsyncSession, now: datetime) -> list[str]:
    # Сторонний пакет может добавлять виды задач. Их имена не входят в метрики.
    kind = case((Job.kind.in_(_JOB_KINDS), Job.kind), else_="other")
    ready = (Job.state == JobState.QUEUED) & (Job.available_at <= now)
    expired = (Job.state == JobState.RUNNING) & (Job.lease_expires_at <= now)
    records = await session.execute(
        select(
            kind,
            Job.state,
            func.count(),
            func.count().filter(ready),
            func.min(Job.available_at).filter(ready),
            func.count().filter(expired),
        ).group_by(kind, Job.state)
    )
    counts = {}
    due = {}
    ages = {}
    expired_leases = {}
    for job_kind, state, count, ready_count, first_ready, expired_count in records:
        counts[job_kind, state] = count
        if state is JobState.QUEUED:
            due[job_kind] = ready_count
            ages[job_kind] = (
                round((now - as_utc(first_ready)).total_seconds(), 3)
                if first_ready is not None
                else 0
            )
        if state is JobState.RUNNING:
            expired_leases[job_kind] = expired_count

    kinds = (*_JOB_KINDS, "other")
    return [
        *_gauge(
            "aelev_media_jobs",
            "Число записей задач по виду и состоянию.",
            (
                (f'{{kind="{job_kind}",state="{state.value}"}}', counts.get((job_kind, state), 0))
                for job_kind in kinds
                for state in JobState
            ),
        ),
        *_gauge(
            "aelev_media_jobs_ready",
            "Число задач, срок начала которых наступил.",
            ((f'{{kind="{job_kind}"}}', due.get(job_kind, 0)) for job_kind in kinds),
        ),
        *_gauge(
            "aelev_media_oldest_ready_job_delay_seconds",
            "Задержка старейшей готовой задачи в секундах.",
            ((f'{{kind="{job_kind}"}}', ages.get(job_kind, 0)) for job_kind in kinds),
        ),
        *_gauge(
            "aelev_media_expired_job_leases",
            "Число действующих записей задач с истёкшей арендой.",
            ((f'{{kind="{job_kind}"}}', expired_leases.get(job_kind, 0)) for job_kind in kinds),
        ),
    ]


async def _delivery_metrics(session: AsyncSession) -> list[str]:
    attempts = await session.execute(
        union_all(
            select(literal("automatic"), AutomaticDeliveryAttempt.state, func.count())
            .where(AutomaticDeliveryAttempt.state.in_(_UNCONFIRMED_STATES))
            .group_by(AutomaticDeliveryAttempt.state),
            select(literal("control"), ControlAttempt.state, func.count())
            .where(ControlAttempt.state.in_(_UNCONFIRMED_STATES))
            .group_by(ControlAttempt.state),
        )
    )
    counts = {(kind, state): count for kind, state, count in attempts}
    return _gauge(
        "aelev_media_unconfirmed_deliveries",
        "Число контрольных и обычных попыток без подтверждения выпуска.",
        (
            (f'{{kind="{kind}",state="{state}"}}', counts.get((kind, state), 0))
            for kind in _DELIVERY_KINDS
            for state in _UNCONFIRMED_STATES
        ),
    )


async def _budget_metrics(session: AsyncSession, now: datetime, ai: OpenAISettings) -> list[str]:
    start, end = _month_bounds(now)
    spent, reserved = (
        await session.execute(
            select(
                func.coalesce(func.sum(AiUsage.actual_microusd), 0),
                func.coalesce(
                    func.sum(AiUsage.maximum_microusd).filter(
                        AiUsage.status == AiUsageState.RESERVED
                    ),
                    0,
                ),
            ).where(AiUsage.reserved_at >= start, AiUsage.reserved_at < end)
        )
    ).one()
    metrics = [
        *_gauge(
            "aelev_media_ai_monthly_spent_microusd",
            "Подтверждённые расходы на ИИ за месяц UTC в микродолларах США.",
            [("", int(spent))],
        ),
        *_gauge(
            "aelev_media_ai_monthly_reserved_microusd",
            "Незакрытый резерв на ИИ за месяц UTC в микродолларах США.",
            [("", int(reserved))],
        ),
    ]
    if ai.api_key is not None:
        metrics.extend(
            _gauge(
                "aelev_media_ai_monthly_limit_microusd",
                "Лимит расходов на ИИ за месяц UTC в микродолларах США.",
                [("", microusd(ai.monthly_budget_usd))],
            )
        )
    return metrics


async def _backup_metrics(session: AsyncSession, now: datetime) -> list[str]:
    previous_day = (now.date() - timedelta(days=1)).isoformat()
    succeeded = (
        select(Job.id)
        .where(
            Job.kind == BACKUP_JOB_KIND,
            Job.idempotency_key == previous_day,
            Job.state == JobState.SUCCEEDED,
        )
        .exists()
    )
    present = await session.scalar(select(succeeded))
    return _gauge(
        "aelev_media_backup_previous_utc_day_missing",
        "Нет успешной копии PostgreSQL за предыдущие сутки UTC.",
        [("", int(not present))],
    )


def build_monitoring_router(
    sessions: async_sessionmaker[AsyncSession],
    *,
    clock: Callable[[], datetime] = utc_now,
    ai: OpenAISettings | None = None,
    backup_enabled: bool | None = None,
) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    budget = ai if ai is not None else OpenAISettings.from_environment()
    backup = (
        BackupJobSettings.from_environment().enabled if backup_enabled is None else backup_enabled
    )

    @router.get("/metrics")
    async def metrics(request: Request, bearer: BearerCredentials) -> PlainTextResponse:
        now = as_utc(clock())
        try:
            async with sessions() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=now, mutation=False
                )
                authorize(principal, Action.VIEW_OPERATIONAL_METRICS)
                queue = await _queue_metrics(session, now)
                deliveries = await _delivery_metrics(session)
                costs = await _budget_metrics(session, now, budget)
                copies = await _backup_metrics(session, now) if backup else []
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except SQLAlchemyError:
            raise HTTPException(503, "Показатели недоступны") from None
        return PlainTextResponse(
            "\n".join([*queue, *deliveries, *costs, *copies, ""]),
            media_type="text/plain; version=0.0.4",
            headers={"Cache-Control": "no-store"},
        )

    return router
