"""Состояние очереди и аудит. Тело задания и ключи доступа остаются на сервере."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import PAGE_RESPONSES, RequestedTotal
from aelev_media_engine.job_models import AttemptState, Job, JobAttempt, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND
from aelev_media_engine.operations.monitoring import _JOB_KINDS
from aelev_media_engine.pagination import count_rows
from aelev_media_engine.security.access import Action, permits
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.models import Actor, SecurityAudit

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2147483647)]


class SystemSummary(BaseModel):
    ready: int
    running: int
    expired: int
    failed: int
    backup_day: date
    backup_complete: bool
    last_backup: datetime | None


class JobSummary(BaseModel):
    id: UUID
    kind: str
    state: JobState
    attempts: int
    max_attempts: int
    updated_at: datetime
    available_at: datetime
    expired: bool
    error: str | None
    backup_day: str | None


class FailureSummary(BaseModel):
    job_id: UUID
    kind: str
    number: int
    state: AttemptState
    current_state: JobState
    finished_at: datetime | None
    error: str | None


class AuditEntry(BaseModel):
    login: str | None
    action: str
    subject_id: UUID
    occurred_at: datetime


def build_operations_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/system", tags=["system"])

    @asynccontextmanager
    async def viewer(
        request: Request, response: Response, bearer: BearerCredentials, *, audit: bool = False
    ) -> AsyncIterator[AsyncSession]:
        response.headers["Cache-Control"] = "no-store"
        async with sessions() as session:
            _, principal = await require_api_session(
                session, request, bearer, now=utc_now(), mutation=False
            )
            if not permits(
                principal, Action.MANAGE_SETTINGS if audit else Action.VIEW_OPERATIONAL_METRICS
            ):
                raise HTTPException(403, "Недостаточно полномочий")
            yield session

    @router.get("", summary="Проверить очередь и последнюю резервную копию")
    async def summary(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> SystemSummary:
        async with viewer(request, response, bearer) as session:
            now = utc_now()
            yesterday = now.date() - timedelta(days=1)
            running = Job.state == JobState.RUNNING
            ready = (Job.state == JobState.QUEUED) & (Job.available_at <= now)
            backup = (Job.kind == BACKUP_JOB_KIND) & (Job.state == JobState.SUCCEEDED)
            row = (
                (
                    await session.execute(
                        select(
                            func.count().filter(ready).label("ready"),
                            func.count().filter(running).label("running"),
                            func.count()
                            .filter(running, Job.lease_expires_at <= now)
                            .label("expired"),
                            func.count().filter(Job.state == JobState.DEAD_LETTER).label("failed"),
                            func.count()
                            .filter(backup, Job.idempotency_key == yesterday.isoformat())
                            .label("backup_complete"),
                            func.max(Job.updated_at).filter(backup).label("last_backup"),
                        )
                    )
                )
                .mappings()
                .one()
            )
            return SystemSummary.model_validate(dict(row, backup_day=yesterday))

    kind = case((Job.kind.in_(_JOB_KINDS), Job.kind), else_="other").label("kind")

    @router.get("/jobs", summary="Показать задания или резервные копии", responses=PAGE_RESPONSES)
    async def jobs(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        group: Literal["all", "backups", "expired", "ready"] = "all",
        state: JobState | None = None,
        job_id: UUID | None = None,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[JobSummary]:
        async with viewer(request, response, bearer) as session:
            now = utc_now()
            expired = (Job.state == JobState.RUNNING) & (Job.lease_expires_at <= now)
            query = select(
                Job.id,
                kind,
                Job.state,
                Job.attempts,
                Job.max_attempts,
                Job.updated_at,
                Job.available_at,
                expired.label("expired"),
                JobAttempt.error_code.label("error"),
                case(
                    (
                        (Job.kind == BACKUP_JOB_KIND)
                        & Job.idempotency_key.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
                        Job.idempotency_key,
                    )
                ).label("backup_day"),
            ).outerjoin(
                JobAttempt, (JobAttempt.job_id == Job.id) & (JobAttempt.number == Job.attempts)
            )
            if job_id:
                query = query.where(Job.id == job_id)
            if state:
                query = query.where(Job.state == state)
            if group == "backups":
                query = query.where(Job.kind == BACKUP_JOB_KIND)
            elif group == "expired":
                query = query.where(expired)
            elif group == "ready":
                query = query.where(Job.state == JobState.QUEUED, Job.available_at <= now)
            if report_total:
                report_total(await count_rows(session, query))
            rows = await session.execute(
                query.order_by(Job.updated_at.desc(), Job.id).offset(offset).limit(limit)
            )
            return [JobSummary.model_validate(row) for row in rows.mappings()]

    @router.get("/errors", summary="Показать ошибки отдельных попыток", responses=PAGE_RESPONSES)
    async def errors(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        job_id: UUID | None = None,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[FailureSummary]:
        async with viewer(request, response, bearer) as session:
            a = JobAttempt
            query = (
                select(
                    a.job_id,
                    kind,
                    a.number,
                    a.state,
                    Job.state.label("current_state"),
                    a.finished_at,
                    a.error_code.label("error"),
                )
                .join(Job, Job.id == a.job_id)
                .where(
                    a.state.in_(
                        [AttemptState.EXPIRED, AttemptState.RETRY, AttemptState.DEAD_LETTER]
                    )
                )
            )
            if job_id:
                query = query.where(a.job_id == job_id)
            if report_total:
                report_total(await count_rows(session, query))
            rows = await session.execute(
                query.order_by(a.finished_at.desc(), a.job_id, a.number.desc())
                .offset(offset)
                .limit(limit)
            )
            return [FailureSummary.model_validate(row) for row in rows.mappings()]

    @router.get("/audit", summary="Показать журнал действий", responses=PAGE_RESPONSES)
    async def audit_log(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        search: Annotated[str | None, Query(max_length=100)] = None,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[AuditEntry]:
        async with viewer(request, response, bearer, audit=True) as session:
            a = SecurityAudit
            query = (
                select(Actor.login, a.action, a.subject_id, a.occurred_at)
                .select_from(a)
                .outerjoin(Actor, Actor.id == a.actor_id)
            )
            if search:
                query = query.where(
                    Actor.login.icontains(search, autoescape=True)
                    | a.action.icontains(search, autoescape=True)
                )
            if report_total:
                report_total(await count_rows(session, query))
            rows = await session.execute(
                query.order_by(a.occurred_at.desc(), a.id).offset(offset).limit(limit)
            )
            return [AuditEntry.model_validate(row) for row in rows.mappings()]

    return router
