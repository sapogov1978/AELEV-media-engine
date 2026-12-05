import asyncio
import hashlib
import hmac
import os
import signal
import sys
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, claim_next
from aelev_media_engine.operations import backup_job
from aelev_media_engine.operations.backup_job import (
    BACKUP_JOB_KIND,
    BackupJobSettings,
    build_backup_handler,
    enqueue_daily_backup,
)
from aelev_media_engine.worker import InvalidJobPayload, LostLease

type Sessions = async_sessionmaker[AsyncSession]


def test_backup_job_requires_explicit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AELEV_MEDIA_BACKUP_ENABLED", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_BACKUP_TIMEOUT_SECONDS", raising=False)
    assert not BackupJobSettings.from_environment().enabled
    with pytest.raises(ValueError):
        build_backup_handler(BackupJobSettings())
    monkeypatch.setenv("AELEV_MEDIA_BACKUP_ENABLED", "true")
    for name in backup_job._REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="AELEV_MEDIA_BACKUP_DATABASE_URL"):
        BackupJobSettings.from_environment()
    for name in backup_job._REQUIRED_ENV:
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("AELEV_MEDIA_BACKUP_TIMEOUT_SECONDS", "12")
    settings = BackupJobSettings.from_environment()
    assert settings.enabled and settings.timeout_seconds == 12


@pytest.mark.postgres
async def test_backup_schedule_enqueues_one_job_per_utc_day(
    database_sessions: Sessions,
) -> None:
    first = datetime(2026, 4, 24, 1, tzinfo=timezone(timedelta(hours=2)))

    async def schedule(now: datetime) -> None:
        async with database_sessions.begin() as session:
            await enqueue_daily_backup(session, now)

    await asyncio.gather(schedule(first), schedule(first + timedelta(minutes=30)))
    await schedule(first + timedelta(hours=1))
    async with database_sessions() as session:
        jobs = (await session.scalars(select(Job).where(Job.kind == BACKUP_JOB_KIND))).all()
        assert {job.idempotency_key: job.payload for job in jobs} == {
            "2026-04-23": {"day": "2026-04-23"},
            "2026-04-24": {"day": "2026-04-24"},
        }
        assert len(jobs) == 2


@pytest.mark.postgres
async def test_backup_checks_utc_day_and_lease_before_launch(
    database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 4, 24, 12, tzinfo=UTC)
    monkeypatch.setattr(backup_job, "utc_now", lambda: now)
    calls: list[tuple[date, float]] = []

    async def record(day: date, timeout: float) -> None:
        calls.append((day, timeout))

    monkeypatch.setattr(backup_job, "_run_backup", record)
    async with database_sessions.begin() as session:
        await enqueue_daily_backup(session, now)
        active = await claim_next(
            session, kinds=[BACKUP_JOB_KIND], now=now, lease_for=timedelta(seconds=5)
        )
        assert isinstance(active, Lease)
    prepare = build_backup_handler(BackupJobSettings(enabled=True)).prepare
    with pytest.raises(InvalidJobPayload):
        await prepare(database_sessions, replace(active, payload={"day": "2026-04-23"}))
    with pytest.raises(LostLease):
        await prepare(database_sessions, replace(active, token=uuid4()))
    assert calls == []
    await prepare(database_sessions, active)
    assert calls == [(now.date(), 4)]


@pytest.mark.postgres
@pytest.mark.parametrize("enabled", [False, True])
async def test_signed_tick_runs_backup_once_when_enabled(
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    secret = "fixture-tick"
    monkeypatch.setenv("AELEV_MEDIA_BACKUP_ENABLED", str(enabled))
    for name in backup_job._REQUIRED_ENV:
        monkeypatch.setenv(name, "fixture")
    days: list[date] = []

    async def record(day: date, _timeout: float) -> None:
        days.append(day)

    def signed_headers() -> dict[str, str]:
        tick_id = str(uuid4())
        timestamp = str(int(datetime.now(UTC).timestamp()))
        digest = hashlib.sha256(b"").hexdigest()
        message = f"v1\n{timestamp}\n{tick_id}\n{digest}".encode()
        signature = hmac.digest(secret.encode(), message, "sha256").hex()
        return {
            "X-AELEV-Tick-ID": tick_id,
            "X-AELEV-Tick-Timestamp": timestamp,
            "X-AELEV-Tick-Signature": f"sha256={signature}",
        }

    monkeypatch.setattr(backup_job, "_run_backup", record)
    inbound = InboundSettings(tick_secret=SecretStr(secret))
    app = create_app(migrated_schema, inbound_settings=inbound)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        tick = "/internal/tick"
        assert (await client.post(tick)).status_code == 401
        headers = signed_headers()
        first = await client.post(tick, headers=headers)
        assert first.status_code == 200, first.text
        duplicate = await client.post(tick, headers=headers)
        assert duplicate.json()["status"] == "duplicate"
        next_tick = await client.post(tick, headers=signed_headers())
        assert next_tick.status_code == 200, next_tick.text

    async with database_sessions() as session:
        jobs = (await session.scalars(select(Job).where(Job.kind == BACKUP_JOB_KIND))).all()
    assert len(days) == len(jobs) == int(enabled)
    if enabled:
        [job] = jobs
        assert job.state is JobState.SUCCEEDED and job.attempts == 1
        assert job.idempotency_key == days[0].isoformat()


async def test_cancelled_backup_ends_process_and_removes_temporary_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = asyncio.Event()
    result: list[tuple[Path, asyncio.subprocess.Process]] = []
    spawn = asyncio.create_subprocess_exec
    today = date(2026, 4, 24)
    monkeypatch.setenv("AELEV_MEDIA_BACKUP_KEY_B64", "fixture-secret")
    monkeypatch.setenv("AELEV_MEDIA_UNRELATED_TOKEN", "another-secret")

    async def launch(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        assert args[1:] == ("-m", "tools.backup", "create", "--day", today.isoformat())
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert environment["AELEV_MEDIA_BACKUP_KEY_B64"] == "fixture-secret"
        assert "AELEV_MEDIA_UNRELATED_TOKEN" not in environment
        directory = Path(environment["TMPDIR"])
        (directory / "archive.dump").touch()
        assert kwargs["stdout"] == kwargs["stderr"] == asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        process = await spawn(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            start_new_session=True,
        )
        result.append((directory, process))
        created.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    job = asyncio.create_task(backup_job._run_backup(today, 30))
    try:
        await asyncio.wait_for(created.wait(), timeout=3)
    finally:
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    [(directory, process)] = result
    assert process.returncode == -signal.SIGKILL
    assert not directory.exists()


async def test_failed_backup_stops_processes_left_by_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    children: list[asyncio.subprocess.Process] = []
    spawn = asyncio.create_subprocess_exec

    async def launch_cli(*_args: str, **_kwargs: object) -> asyncio.subprocess.Process:
        code = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
            "pass_fds=(int(sys.argv[1]),))\n"
            "raise SystemExit(7)"
        )
        process = await spawn(
            sys.executable,
            "-c",
            code,
            str(writer),
            pass_fds=(writer,),
            start_new_session=True,
        )
        children.append(process)
        os.close(writer)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch_cli)
    try:
        with pytest.raises(RuntimeError, match="Не удалось создать резервную копию"):
            await backup_job._run_backup(date(2026, 4, 24), 5)
        async with asyncio.timeout(2):
            while True:
                try:
                    assert os.read(reader, 1) == b""
                except BlockingIOError:
                    await asyncio.sleep(0.01)
                else:
                    break
    finally:
        os.close(reader)
        if children:
            with suppress(ProcessLookupError):
                os.killpg(children[0].pid, signal.SIGKILL)
        else:
            os.close(writer)
