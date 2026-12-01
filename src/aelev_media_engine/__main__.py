import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import timedelta
from math import isfinite

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.worker import InvalidJobPayload, run_batch

PROBE_KIND = "system.database_probe"


async def database_probe(session: AsyncSession, lease: Lease) -> None:
    if lease.payload:
        raise InvalidJobPayload("Проверка базы принимает пустой объект")
    await session.execute(text("SELECT 1"))


async def _worker(args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]) -> None:
    handlers = {PROBE_KIND: database_probe}
    while True:
        result = await run_batch(
            sessions,
            handlers,
            max_jobs=args.max_jobs,
            max_seconds=args.max_seconds,
            lease_for=timedelta(seconds=args.lease_seconds),
        )
        if args.once or result.claimed or result.exhausted or result.timed_out:
            print(json.dumps(asdict(result)), flush=True)
        if args.once:
            return
        await asyncio.sleep(1)


async def _run(args: argparse.Namespace) -> None:
    engine = create_engine(Settings.from_environment())
    try:
        sessions = create_sessions(engine)
        if args.command == "worker":
            await _worker(args, sessions)
        else:
            async with sessions.begin() as session:
                enqueued = await enqueue(
                    session,
                    kind=PROBE_KIND,
                    idempotency_key=args.key,
                    payload={},
                    now=utc_now(),
                )
            print(json.dumps({"id": str(enqueued.id), "created": enqueued.created}))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m aelev_media_engine")
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker", help="Обработать задачи")
    worker.add_argument("--once", action="store_true", help="Обработать одну порцию")
    worker.add_argument("--max-jobs", type=int, default=20)
    worker.add_argument("--max-seconds", type=float, default=30)
    worker.add_argument("--lease-seconds", type=int, default=60)
    probe = commands.add_parser("enqueue-probe", help="Поставить в очередь проверку базы")
    probe.add_argument("--key", required=True)
    args = parser.parse_args()
    if args.command == "worker" and (
        args.max_jobs < 1
        or not isfinite(args.max_seconds)
        or args.max_seconds <= 0
        or args.lease_seconds < 1
    ):
        parser.error("Лимиты порции и срок аренды должны быть положительными")
    if args.command == "enqueue-probe" and not 1 <= len(args.key) <= 200:
        parser.error("Длина ключа должна составлять от 1 до 200 символов")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
