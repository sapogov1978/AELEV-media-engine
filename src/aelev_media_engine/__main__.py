import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import timedelta
from math import isfinite

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.job_handlers import PROBE_KIND
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.source_adapters.contracts import SourceAdapterError
from aelev_media_engine.source_adapters.github import github_repository_address
from aelev_media_engine.source_adapters.telegram import telegram_channel_address
from aelev_media_engine.source_sync import normalize_external_address
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceKind,
    SourceOperation,
    SourceStatus,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    SourceNotFound,
    find_confirmed_repository,
    update_source,
)
from aelev_media_engine.worker import run_batch


async def _worker(args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]) -> None:
    handlers = build_configured_job_handlers(sessions)
    schedule_due = schedule_for(handlers)
    while True:
        result = await run_batch(
            sessions,
            handlers,
            max_jobs=args.max_jobs,
            max_seconds=args.max_seconds,
            lease_for=timedelta(seconds=args.lease_seconds),
            schedule_due=schedule_due,
        )
        if args.once or result.claimed or result.exhausted or result.timed_out:
            print(json.dumps(asdict(result)), flush=True)
        if args.once:
            return
        await asyncio.sleep(1)


async def _source_analysis(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with sessions.begin() as session:
        actor = await session.scalar(
            select(Actor).where(Actor.login == args.editor.lower(), Actor.enabled.is_(True))
        )
        if actor is None:
            raise AuthorizationError("Укажите логин действующего редактора")
        principal = await principal_for_actor(session, actor)
        authorize(principal, Action.MANAGE_SOURCES)
        if args.section == "internal":
            owner, name = github_repository_address(args.url)
            url = f"https://github.com/{owner}/{name}"
            source = await find_confirmed_repository(session, owner, name, lock=True)
        else:
            url = normalize_external_address(args.url)
            if (username := telegram_channel_address(url)) is not None:
                url = f"https://t.me/{username}"
            matches = await session.scalars(
                select(Source)
                .where(
                    Source.kind == SourceKind.EXTERNAL,
                    Source.status != SourceStatus.ARCHIVED,
                    Source.access.in_((SourceAccess.PUBLIC, SourceAccess.AUTHORIZED)),
                    Source.url == url,
                )
                .limit(2)
                .with_for_update()
            )
            rows = matches.all()
            source = rows[0] if len(rows) == 1 else None
        if source is None:
            raise SourceNotFound("Укажите адрес подключённого и проверенного источника")
        permissions = {SourceOperation(permission) for permission in source.permissions}
        if args.allow:
            permissions.update((SourceOperation.STORE, SourceOperation.MODEL))
        else:
            permissions.discard(SourceOperation.MODEL)
        await update_source(
            session,
            source.id,
            SourceUpdate(permissions=frozenset(permissions)),
            principal,
            kind=SourceKind(source.kind),
        )
    print(json.dumps({"url": url, "analysis_allowed": args.allow}))


async def _run(args: argparse.Namespace) -> None:
    engine = create_engine(Settings.from_environment())
    try:
        sessions = create_sessions(engine)
        if args.command == "worker":
            await _worker(args, sessions)
        elif args.command == "source-analysis":
            await _source_analysis(args, sessions)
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
    policy = commands.add_parser(
        "source-analysis", help="Настроить допуск к анализу материалов источника"
    )
    policy.add_argument("section", choices=("internal", "external"))
    policy.add_argument("url")
    policy.add_argument("--editor", required=True, help="Логин редактора для журнала")
    permission = policy.add_mutually_exclusive_group(required=True)
    permission.add_argument("--allow", action="store_true", help="Разрешить хранение и анализ")
    permission.add_argument("--deny", action="store_true", help="Прекратить передачу модели")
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
    try:
        asyncio.run(_run(args))
    except (AuthorizationError, SourceNotFound, SourceAdapterError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
