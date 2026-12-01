"""Чтение результата контрольной задачи для проверки расписания Render."""

import argparse
import asyncio
import json
import sys
from datetime import datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import as_utc

MAX_START_DELAY_SECONDS = 25 * 60
type ProbeReport = dict[str, str | float | int | bool | None]


def measure_start(
    job_id: UUID, due_at: datetime, started_at: datetime | None, state: JobState, attempts: int
) -> ProbeReport:
    due_at = as_utc(due_at)
    if started_at is not None:
        started_at = as_utc(started_at)
    delay = (started_at - due_at).total_seconds() if started_at is not None else None
    within_limit = delay is not None and 0 <= delay <= MAX_START_DELAY_SECONDS
    return {
        "job_id": str(job_id),
        "due_at": due_at.isoformat(),
        "started_at": started_at.isoformat() if started_at is not None else None,
        "start_delay_seconds": delay,
        "max_start_delay_seconds": MAX_START_DELAY_SECONDS,
        "job_state": state.value,
        "attempts": attempts,
        "passed": within_limit and state is JobState.SUCCEEDED,
    }


async def read_probe(job_id: UUID, due_at: datetime) -> ProbeReport | None:
    engine = create_engine(Settings.from_environment())
    try:
        async with asyncio.timeout(10), engine.connect() as connection:
            statement = (
                select(Job.state, Job.attempts, JobAttempt.started_at)
                .outerjoin(JobAttempt, and_(JobAttempt.job_id == Job.id, JobAttempt.number == 1))
                .where(Job.id == job_id)
            )
            result = (await connection.execute(statement)).one_or_none()
            if result is None:
                return None
            state, attempts, started_at = result._tuple()
            return measure_start(job_id, due_at, started_at, state, attempts)
    finally:
        await engine.dispose()


def parse_due_at(value: str) -> datetime:
    try:
        return as_utc(datetime.fromisoformat(value))
    except ValueError:
        raise argparse.ArgumentTypeError("ожидается дата ISO 8601 с часовым поясом") from None


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m aelev_media_engine.render_pilot")
    parser.add_argument("job_id", type=UUID)
    parser.add_argument("--due-at", required=True, type=parse_due_at)
    args = parser.parse_args()
    try:
        report = asyncio.run(read_probe(args.job_id, args.due_at))
    except (SQLAlchemyError, TimeoutError, ValidationError):
        print(json.dumps({"error": "probe_read_failed"}), file=sys.stderr)
        return 2
    if report is None:
        print(json.dumps({"error": "probe_not_found"}), file=sys.stderr)
        return 2
    print(json.dumps(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
