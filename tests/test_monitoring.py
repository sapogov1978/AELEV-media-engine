from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_api import (
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    create_owner,
    csrf,
    login,
)

from aelev_media_engine.ai.budget import AiUsage, AiUsageState, _month_bounds
from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND
from aelev_media_engine.operations.monitoring import build_monitoring_router
from aelev_media_engine.publication.control_route_models import (
    ControlApproval,
    ControlAttempt,
    ControlRoute,
)
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.security.api import build_security_router


@pytest.mark.postgres
async def test_metrics_aggregates_queue_and_budget_for_roles_with_reports_access(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    now = utc_now()
    month_start, _ = _month_bounds(now)
    sensitive = "synthetic-secret-value"
    async with database_sessions.begin() as session:
        for kind, state, delay, lease in (
            ("sources.refresh", JobState.QUEUED, -17, None),
            ("sources.refresh", JobState.QUEUED, 20, None),
            ("editorial.translate", JobState.RUNNING, -17, -1),
            ("editorial.translate", JobState.RUNNING, -17, 1),
            (sensitive, JobState.DEAD_LETTER, -50, None),
        ):
            session.add(
                Job(
                    id=uuid4(),
                    kind=kind,
                    idempotency_key=str(uuid4()),
                    payload={"secret": sensitive},
                    state=state,
                    available_at=now + timedelta(seconds=delay),
                    max_attempts=3,
                    attempts=int(state is not JobState.QUEUED),
                    lease_token=uuid4() if lease is not None else None,
                    lease_expires_at=now + timedelta(seconds=lease) if lease is not None else None,
                    created_at=now - timedelta(minutes=2),
                    updated_at=now,
                )
            )
        for usage_time, amount in (
            (month_start, 24_000),
            (month_start, None),
            (month_start - timedelta(days=1), 900_000),
        ):
            session.add(
                AiUsage(
                    id=uuid4(),
                    task="translation",
                    model=sensitive,
                    prompt_version="test",
                    schema_version=1,
                    reserved_at=usage_time,
                    maximum_microusd=63_000,
                    status=AiUsageState.RESERVED if amount is None else AiUsageState.SETTLED,
                    settled_at=usage_time if amount is not None else None,
                    actual_microusd=amount,
                    input_tokens=50 if amount is not None else None,
                    output_tokens=10 if amount is not None else None,
                )
            )

    app = FastAPI()
    app.include_router(
        build_security_router(database_sessions, bootstrap_token=SecretStr(_BOOTSTRAP_TOKEN))
    )
    app.include_router(
        build_monitoring_router(
            database_sessions,
            clock=lambda: now,
            ai=OpenAISettings(api_key=SecretStr(sensitive), monthly_budget_usd=Decimal("1.25")),
            backup_enabled=True,
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://editor.test"
    ) as app_client:
        unauthorized = await app_client.get("/metrics")
        assert unauthorized.status_code == 401
        assert "aelev_media_jobs" not in unauthorized.text
        owner_id = UUID(await create_owner(app_client))
        async with database_sessions.begin() as session:
            address = f"https://media.example.test/{sensitive}"
            target = Destination(id=uuid4(), language=Language.RU, url=address, enabled=True)
            session.add(
                Platform(id=uuid4(), name=sensitive, version=1, enabled=True, destinations=[target])
            )
            await session.flush()
            route = ControlRoute(
                id=uuid4(),
                destination_id=target.id,
                version=1,
                platform_version=1,
                destination_url=address,
                language=Language.RU,
                adapter_key=sensitive,
                credential_ref=sensitive,
                proposed_at=now,
            )
            session.add(route)
            await session.flush()
            approval = ControlApproval(
                id=uuid4(),
                route_id=route.id,
                actor_id=owner_id,
                text=sensitive,
                content_digest="0" * 64,
                scheduled_at=now,
                approved_at=now,
            )
            session.add(approval)
            await session.flush()
            session.add(
                ControlAttempt(
                    id=uuid4(), approval_id=approval.id, state="unknown", reserved_at=now
                )
            )
        await login(app_client, "owner", _OWNER_PASSWORD)
        result = await app_client.get("/metrics")
        assert result.status_code == 200, result.text
        assert result.headers["cache-control"] == "no-store"
        assert result.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
        assert sensitive not in result.text
        lines = set(result.text.splitlines())
        assert {
            'aelev_media_jobs{kind="sources.refresh",state="queued"} 2',
            'aelev_media_jobs{kind="other",state="dead_letter"} 1',
            'aelev_media_jobs_ready{kind="sources.refresh"} 1',
            'aelev_media_oldest_ready_job_delay_seconds{kind="sources.refresh"} 17.0',
            'aelev_media_expired_job_leases{kind="editorial.translate"} 1',
            'aelev_media_unconfirmed_deliveries{kind="control",state="unknown"} 1',
            "aelev_media_ai_monthly_spent_microusd 24000",
            "aelev_media_ai_monthly_reserved_microusd 63000",
            "aelev_media_ai_monthly_limit_microusd 1250000",
            "aelev_media_backup_previous_utc_day_missing 1",
        } <= lines
        yesterday = now - timedelta(days=1)
        async with database_sessions.begin() as session:
            session.add(
                Job(
                    id=uuid4(),
                    kind=BACKUP_JOB_KIND,
                    idempotency_key=yesterday.date().isoformat(),
                    payload={"day": yesterday.date().isoformat()},
                    state=JobState.SUCCEEDED,
                    available_at=yesterday,
                    max_attempts=3,
                    attempts=1,
                    created_at=yesterday,
                    updated_at=yesterday,
                )
            )
        copied = await app_client.get("/metrics")
        assert copied.status_code == 200
        assert "aelev_media_backup_previous_utc_day_missing 0" in copied.text
        created = await app_client.post(
            "/api/v1/auth/actors",
            headers=csrf(app_client),
            json={"login": "author", "password": _OWNER_PASSWORD, "roles": ["operator"]},
        )
        assert created.status_code == 201, created.text
        await login(app_client, "author", _OWNER_PASSWORD)
        forbidden = await app_client.get("/metrics")
        assert forbidden.status_code == 403
        assert "aelev_media_jobs" not in forbidden.text
