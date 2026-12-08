import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import timedelta
from getpass import GetPassWarning
from math import isfinite
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND
from aelev_media_engine.cli_support import CommandHandler, command_editor
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.image_storage import ImageStorageSettings, S3ImageStorage
from aelev_media_engine.inbound_adapters.discovery import inbound_adapter_modules
from aelev_media_engine.job_handlers import PROBE_KIND
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.publication.registry import PlatformNotFound, PublicationConflict
from aelev_media_engine.runtime_environment import runtime_overrides
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.access import Action, AuthorizationError
from aelev_media_engine.setup_config import configured_store
from aelev_media_engine.setup_db import _migrate
from aelev_media_engine.setup_state import (
    DatabaseSetupStore,
    SettingsStore,
    check_unencrypted_start,
    database_store_from_environment,
)
from aelev_media_engine.setup_web import installation_ai_settings
from aelev_media_engine.source_adapters.contracts import SourceAdapterError
from aelev_media_engine.source_sync import (
    canonical_external_source_address,
    internal_repository_address,
)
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
    installation = args.installation
    storage_settings = (
        installation.storage if installation else ImageStorageSettings.from_environment()
    )
    storage = S3ImageStorage(storage_settings) if storage_settings is not None else None
    try:
        publication = configure_publication_runtime(
            sessions,
            build_configured_job_handlers(
                sessions,
                image_storage=storage,
                openai_settings=installation_ai_settings(installation) if installation else None,
            ),
            image_storage=storage,
        )
        schedule_due = schedule_for(
            publication.handlers,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            automatic_adapters=publication.automatic_adapters,
            metrics_providers=publication.metrics_providers,
        )
        while True:
            await publication.refresh()
            result = await run_batch(
                sessions,
                publication.handlers,
                max_jobs=args.max_jobs,
                max_seconds=args.max_seconds,
                lease_for=timedelta(seconds=args.lease_seconds),
                schedule_due=schedule_due,
                background_kinds=frozenset((METRICS_COLLECTION_KIND, BACKUP_JOB_KIND)),
            )
            if args.once or result.claimed or result.exhausted or result.timed_out:
                print(json.dumps(asdict(result)), flush=True)
            if args.once:
                return
            await asyncio.sleep(installation.worker.interval if installation else 1)
            if installation and await args.store.read() != installation:
                return
    finally:
        if storage is not None:
            storage.close()


async def _source_analysis(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with sessions.begin() as session:
        principal = await command_editor(session, args.editor, Action.MANAGE_SOURCES)
        if args.section == "internal":
            owner, name, url = internal_repository_address(args.url)
            source = await find_confirmed_repository(session, owner, name, lock=True)
        else:
            url = canonical_external_source_address(args.url)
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


async def _enqueue_probe(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with sessions.begin() as session:
        enqueued = await enqueue(
            session,
            kind=PROBE_KIND,
            idempotency_key=args.key,
            payload={},
            now=utc_now(),
        )
    print(json.dumps({"id": str(enqueued.id), "created": enqueued.created}))


async def _run(args: argparse.Namespace) -> None:
    cloud_store = database_store_from_environment()
    local_store = configured_store() if cloud_store is None else None
    if local_store is not None and local_store.handoff.exists():
        handoff = local_store.load()
        if handoff is not None:
            cloud_store = DatabaseSetupStore(
                handoff.database_settings(), local_store.key.read_bytes()
            )
    try:
        if args.command == "migrate" and cloud_store is not None:
            active = await cloud_store.migration_database()
            await asyncio.to_thread(_migrate, active.database_url, Path.cwd())
            return
        await _run_configured(args, cloud_store or local_store)
    finally:
        if cloud_store is not None:
            await cloud_store.close()


async def _run_configured(args: argparse.Namespace, store: SettingsStore | None) -> None:
    args.store = store
    while True:
        args.installation = await store.read() if store else None
        config = args.installation
        if config and store:
            active = config.database_settings()
            environment = store.credential_environment() | config.runtime_values()
        else:
            active = Settings.from_environment()
            environment = {}
        if args.command == "migrate":
            await asyncio.to_thread(_migrate, active.database_url, Path.cwd())
            return
        if (
            config
            and args.command == "worker"
            and not args.once
            and config.worker.mode != "process"
        ):
            return
        engine = create_engine(active)
        try:
            if config is None:
                await check_unencrypted_start(engine)
            handler: CommandHandler = args.handler
            with runtime_overrides(environment):
                await handler(args, create_sessions(engine))
        finally:
            await engine.dispose()
        if not config or args.command != "worker" or args.once:
            return


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m aelev_media_engine")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Обновить схему базы установки")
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
    worker.set_defaults(handler=_worker)
    probe.set_defaults(handler=_enqueue_probe)
    policy.set_defaults(handler=_source_analysis)
    for module in (*adapter_modules("cli"), *inbound_adapter_modules("cli")):
        module.register_cli(commands)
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
    except (
        AuthorizationError,
        SourceNotFound,
        SourceAdapterError,
        PlatformNotFound,
        PublicationConflict,
        ValueError,
    ) as error:
        parser.exit(1, f"{error}\n")
    except GetPassWarning:
        parser.exit(1, "Откройте команду в терминале с защищённым вводом.\n")


if __name__ == "__main__":
    main()
