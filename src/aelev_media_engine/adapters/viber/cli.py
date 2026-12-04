import argparse
import json
from dataclasses import asdict
from os import environ

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.viber.control import (
    VIBER_ADAPTER_KEY,
    ViberControlAccount,
    viber_channel_url,
)
from aelev_media_engine.adapters.viber.webhook import (
    ViberChannel,
    discover_viber_channel,
    register_viber_webhook,
    store_viber_credential,
    viber_callback_origin,
)
from aelev_media_engine.cli_support import (
    CommandParsers,
    command_editor,
    enabled_destination_id,
    provider_token,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.access import Action, AuthorizationError
from aelev_media_engine.security.credentials import CredentialVault


async def _confirmed_viber_channel(channel_name: str) -> tuple[ViberChannel, SecretStr]:
    configured = environ.get("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", "").strip()
    token = SecretStr(configured) if configured else provider_token("токен канала Viber")
    channel = await discover_viber_channel(token)
    if channel.name.casefold() != channel_name.strip().casefold():
        raise ValueError("Название канала Viber отличается от указанного")
    return channel, token


async def _connect_viber_webhook(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    origin = viber_callback_origin(args.origin)
    async with sessions() as session:
        editor = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
    vault = CredentialVault.from_environment()
    channel, token = await _confirmed_viber_channel(args.channel_name)
    async with sessions.begin() as session:
        current = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS, lock=True)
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
        editor = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
        destination_id = await enabled_destination_id(session, channel_url)
    vault = CredentialVault.from_environment()
    channel, token = await _confirmed_viber_channel(args.channel_name)
    if len(channel.sender_ids) != 1:
        raise ValueError("Для контрольной отправки нужен один суперадминистратор Viber")
    async with sessions.begin() as session:
        current = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS, lock=True)
        if current.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подготовки маршрута")
        if await enabled_destination_id(session, channel_url) != destination_id:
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


def register_cli(commands: CommandParsers) -> None:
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
    viber.set_defaults(handler=_connect_viber_webhook)
    viber_control.set_defaults(handler=_prepare_viber_control)
