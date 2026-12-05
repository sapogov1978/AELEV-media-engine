import asyncio
import os
import signal
import sys
from contextlib import suppress
from datetime import date, datetime
from tempfile import TemporaryDirectory
from typing import Self

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import Lease, as_utc, enqueue, lock_current_lease, utc_now
from aelev_media_engine.worker import Handler, InvalidJobPayload, LostLease, PreparedHandler

BACKUP_JOB_KIND = "operations.backup"
_REQUIRED_ENV = (
    "AELEV_MEDIA_BACKUP_DATABASE_URL",
    "AELEV_MEDIA_BACKUP_KEY_B64",
    "AELEV_MEDIA_BACKUP_S3_ENDPOINT",
    "AELEV_MEDIA_BACKUP_S3_REGION",
    "AELEV_MEDIA_BACKUP_S3_BUCKET",
    "AELEV_MEDIA_BACKUP_S3_ACCESS_KEY",
    "AELEV_MEDIA_BACKUP_S3_SECRET_KEY",
)
_BACKUP_ENV = (
    *_REQUIRED_ENV,
    "AELEV_MEDIA_BACKUP_SCHEMA",
    "AELEV_MEDIA_IMAGE_S3_ENDPOINT",
    "AELEV_MEDIA_IMAGE_S3_REGION",
    "AELEV_MEDIA_IMAGE_S3_BUCKET",
    "AELEV_MEDIA_IMAGE_S3_ACCESS_KEY",
    "AELEV_MEDIA_IMAGE_S3_SECRET_KEY",
    "PATH",
    "PYTHONPATH",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


class BackupJobSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    enabled: bool = False
    timeout_seconds: float = Field(default=20, ge=1, le=55)

    @classmethod
    def from_environment(cls) -> Self:
        settings = cls.model_validate(
            {
                "enabled": os.environ.get("AELEV_MEDIA_BACKUP_ENABLED") or "false",
                "timeout_seconds": os.environ.get("AELEV_MEDIA_BACKUP_TIMEOUT_SECONDS") or 20,
            }
        )
        if settings.enabled:
            missing = [key for key in _REQUIRED_ENV if not os.environ.get(key, "").strip()]
            if missing:
                raise ValueError("Заполните настройки резервного копирования " + ", ".join(missing))
        return settings


async def enqueue_daily_backup(session: AsyncSession, now: datetime) -> None:
    now = as_utc(now)
    day = now.date().isoformat()
    await enqueue(session, kind=BACKUP_JOB_KIND, idempotency_key=day, payload={"day": day}, now=now)


async def _stop_backup(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def _run_backup(day: date, timeout: float) -> None:
    environment = {key: os.environ[key] for key in _BACKUP_ENV if key in os.environ}
    with TemporaryDirectory(prefix="aelev-backup-job-") as directory:
        # Родитель удаляет временные файлы после остановки группы процессов.
        environment["TMPDIR"] = directory
        start = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tools.backup",
                "create",
                "--day",
                day.isoformat(),
                env=environment,
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        )
        try:
            async with asyncio.timeout(timeout):
                process = await asyncio.shield(start)
                result = await process.wait()
        except (TimeoutError, asyncio.CancelledError):
            with suppress(OSError):
                await _stop_backup(await start)
            raise
        if result != 0:
            await _stop_backup(process)
            raise RuntimeError("Не удалось создать резервную копию")


async def _done(_session: AsyncSession, _lease: Lease) -> None:
    return None


def build_backup_handler(settings: BackupJobSettings) -> PreparedHandler:
    if not settings.enabled:
        raise ValueError("Включите резервное копирование перед запуском задачи")

    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        now = utc_now()
        if lease.payload != {"day": now.date().isoformat()}:
            raise InvalidJobPayload("Задача копирования относится к другому дню UTC")
        async with sessions.begin() as session:
            if not await lock_current_lease(session, lease, now=now):
                raise LostLease
        remaining = (lease.expires_at - utc_now()).total_seconds() - 1
        if remaining <= 0:
            raise LostLease
        await _run_backup(now.date(), min(settings.timeout_seconds, remaining))
        return _done

    return PreparedHandler(prepare)
