import argparse
import asyncio
import json
import warnings
from dataclasses import asdict, replace
from datetime import timedelta
from getpass import GetPassWarning, getpass
from math import isfinite
from os import environ
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.image_storage import ImageStorageSettings, S3ImageStorage
from aelev_media_engine.job_handlers import PROBE_KIND
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.mastodon import MASTODON_ADAPTER_KEY, MastodonAccount
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.publication.registry import PlatformNotFound, PublicationConflict
from aelev_media_engine.publication.telegram_publisher import (
    TELEGRAM_ADAPTER_KEY,
    TelegramAccount,
    discover_telegram_channel,
    telegram_public_channel_username,
)
from aelev_media_engine.publication.viber_control import (
    VIBER_ADAPTER_KEY,
    ViberControlAccount,
    viber_channel_url,
)
from aelev_media_engine.publication.viber_webhook import (
    ViberChannel,
    discover_viber_channel,
    register_viber_webhook,
    store_viber_credential,
    viber_callback_origin,
)
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.credentials import CredentialVault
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
    storage_settings = ImageStorageSettings.from_environment()
    storage = S3ImageStorage(storage_settings) if storage_settings is not None else None
    try:
        publication = configure_publication_runtime(
            sessions, build_configured_job_handlers(sessions), image_storage=storage
        )
        schedule_due = schedule_for(
            publication.handlers, automatic_adapter_keys=publication.automatic_adapter_keys
        )
        while True:
            result = await run_batch(
                sessions,
                publication.handlers,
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
    finally:
        if storage is not None:
            storage.close()


async def _command_editor(
    session: AsyncSession, login: str, action: Action, *, lock: bool = False
) -> Principal:
    query = select(Actor).where(Actor.login == login.lower(), Actor.enabled.is_(True))
    if lock:
        query = query.with_for_update(read=True)
    actor = await session.scalar(query)
    if actor is None:
        raise AuthorizationError("Укажите логин действующего редактора")
    principal = await principal_for_actor(session, actor)
    authorize(principal, action)
    return principal


async def _source_analysis(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with sessions.begin() as session:
        principal = await _command_editor(session, args.editor, Action.MANAGE_SOURCES)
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


def _provider_token(label: str) -> SecretStr:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        token = getpass(f"Введите {label}: ")
    if not token or any(char.isspace() for char in token):
        raise ValueError(f"Укажите действующий {label}")
    return SecretStr(token)


async def _enabled_destination_id(session: AsyncSession, url: str) -> UUID:
    matches = (
        (
            await session.execute(
                select(Destination.id, Destination.enabled, Platform.enabled)
                .join(Platform)
                .where(Destination.url == url)
                .limit(2)
            )
        )
        .tuples()
        .all()
    )
    if len(matches) != 1:
        raise PlatformNotFound("В реестре нужен один языковой аккаунт с этим адресом")
    destination_id, destination_enabled, platform_enabled = matches[0]
    if not destination_enabled or not platform_enabled:
        raise PublicationConflict("Назначение выключено")
    return destination_id


async def _connect_telegram(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    username = telegram_public_channel_username(args.channel_url)
    channel_url = f"https://t.me/{username}"
    async with sessions() as session:
        editor = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
        destination_id = await _enabled_destination_id(session, channel_url)

    vault = CredentialVault.from_environment()
    token = _provider_token("токен бота Telegram")
    chat_id = await discover_telegram_channel(channel_url, token)
    account = TelegramAccount(credential_id=uuid4(), channel_url=channel_url, chat_id=chat_id)
    async with sessions.begin() as session:
        current_editor = await _command_editor(
            session, args.editor, Action.MANAGE_DESTINATIONS, lock=True
        )
        if current_editor.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подключения канала")
        if await _enabled_destination_id(session, account.channel_url) != destination_id:
            raise PublicationConflict("Аккаунт изменился во время подключения канала")
        credential_id = await vault.store(
            session, account.scope, token, actor_id=current_editor.actor_id
        )
        route = await propose_control_route(
            session,
            destination_id,
            adapter_key=TELEGRAM_ADAPTER_KEY,
            credential_ref=str(credential_id),
            expected_destination_url=account.channel_url,
            now=utc_now(),
        )
    print(
        json.dumps(
            {
                "route_id": str(route.id),
                "account": asdict(replace(account, credential_id=credential_id)),
            },
            default=str,
        )
    )


async def _connect_mastodon(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    parsed = urlsplit(args.account_url)
    account = MastodonAccount(
        credential_id=uuid4(),
        origin=f"{parsed.scheme}://{parsed.netloc}",
        account_url=args.account_url,
        account_id=args.account_id,
        max_characters=args.max_characters,
    )
    vault = CredentialVault.from_environment()
    token = _provider_token("OAuth-токен Mastodon")
    async with sessions.begin() as session:
        editor = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
        matches = (
            await session.scalars(
                select(Destination.id).where(Destination.url == account.account_url).limit(2)
            )
        ).all()
        if len(matches) != 1:
            raise PlatformNotFound("В реестре нужен один языковой аккаунт с этим адресом")
        credential_id = await vault.store(
            session,
            account.scope,
            token,
            actor_id=editor.actor_id,
        )
        route = await propose_control_route(
            session,
            matches[0],
            adapter_key=MASTODON_ADAPTER_KEY,
            credential_ref=str(credential_id),
            expected_destination_url=account.account_url,
            now=utc_now(),
        )
    print(
        json.dumps(
            {
                "route_id": str(route.id),
                "account": asdict(replace(account, credential_id=credential_id)),
            },
            default=str,
        )
    )


async def _confirmed_viber_channel(channel_name: str) -> tuple[ViberChannel, SecretStr]:
    configured = environ.get("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", "").strip()
    token = SecretStr(configured) if configured else _provider_token("токен канала Viber")
    channel = await discover_viber_channel(token)
    if channel.name.casefold() != channel_name.strip().casefold():
        raise ValueError("Название канала Viber отличается от указанного")
    return channel, token


async def _connect_viber_webhook(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    origin = viber_callback_origin(args.origin)
    async with sessions() as session:
        editor = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
    vault = CredentialVault.from_environment()
    channel, token = await _confirmed_viber_channel(args.channel_name)
    async with sessions.begin() as session:
        current = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS, lock=True)
        if current.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подключения канала")
        credential_id = await store_viber_credential(
            session, vault, channel, token, actor_id=current.actor_id
        )
    await register_viber_webhook(token, credential_id, origin=origin)
    print(json.dumps({"webhook": "registered", "credential_id": str(credential_id)}))


async def _prepare_viber_control(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    channel_url = viber_channel_url(
        args.channel_url or environ.get("AELEV_MEDIA_VIBER_CHANNEL_URL", "")
    )
    async with sessions() as session:
        editor = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
        destination_id = await _enabled_destination_id(session, channel_url)
    vault = CredentialVault.from_environment()
    channel, token = await _confirmed_viber_channel(args.channel_name)
    if len(channel.sender_ids) != 1:
        raise ValueError("Для контрольной отправки нужен один суперадминистратор Viber")
    async with sessions.begin() as session:
        current = await _command_editor(session, args.editor, Action.MANAGE_DESTINATIONS, lock=True)
        if current.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подготовки маршрута")
        if await _enabled_destination_id(session, channel_url) != destination_id:
            raise PublicationConflict("Аккаунт изменился во время подготовки маршрута")
        credential_id = await store_viber_credential(
            session, vault, channel, token, actor_id=current.actor_id
        )
        account = ViberControlAccount(credential_id, channel_url, channel.id)
        route = await propose_control_route(
            session,
            destination_id,
            adapter_key=VIBER_ADAPTER_KEY,
            credential_ref=str(credential_id),
            expected_destination_url=account.channel_url,
            now=utc_now(),
        )
    print(json.dumps({"route_id": str(route.id), "account": asdict(account)}, default=str))


async def _run(args: argparse.Namespace) -> None:
    engine = create_engine(Settings.from_environment())
    try:
        sessions = create_sessions(engine)
        if args.command == "worker":
            await _worker(args, sessions)
        elif args.command == "source-analysis":
            await _source_analysis(args, sessions)
        elif args.command == "connect-mastodon":
            await _connect_mastodon(args, sessions)
        elif args.command == "connect-telegram":
            await _connect_telegram(args, sessions)
        elif args.command == "connect-viber-webhook":
            await _connect_viber_webhook(args, sessions)
        elif args.command == "prepare-viber-control":
            await _prepare_viber_control(args, sessions)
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
    mastodon = commands.add_parser("connect-mastodon", help="Подготовить маршрут аккаунта Mastodon")
    mastodon.add_argument("account_url", help="HTTPS-адрес языкового аккаунта из реестра")
    mastodon.add_argument("--account-id", required=True, help="ID владельца из Mastodon")
    mastodon.add_argument("--editor", required=True, help="Логин редактора для журнала")
    mastodon.add_argument("--max-characters", type=int, default=500)
    telegram = commands.add_parser("connect-telegram", help="Подготовить маршрут канала Telegram")
    telegram.add_argument("channel_url", help="Публичный адрес языкового канала из реестра")
    telegram.add_argument("--editor", required=True, help="Логин редактора для журнала")
    viber = commands.add_parser("connect-viber-webhook", help="Подключить webhook канала Viber")
    viber.add_argument("--origin", required=True, help="Основной HTTPS-адрес Media Engine")
    viber.add_argument("--channel-name", required=True, help="Название канала из Viber")
    viber.add_argument("--editor", required=True, help="Логин редактора для журнала")
    viber_control = commands.add_parser(
        "prepare-viber-control", help="Подготовить контрольную отправку Viber"
    )
    viber_control.add_argument("channel_url", nargs="?", help="Ссылка-приглашение на канал")
    viber_control.add_argument("--channel-name", required=True, help="Название канала из Viber")
    viber_control.add_argument("--editor", required=True, help="Логин редактора для журнала")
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
