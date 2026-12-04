import argparse
import json
from dataclasses import asdict, replace
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.telegram.publisher import (
    TELEGRAM_ADAPTER_KEY,
    TelegramAccount,
    discover_telegram_channel,
    telegram_public_channel_username,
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


async def _connect_telegram(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    username = telegram_public_channel_username(args.channel_url)
    channel_url = f"https://t.me/{username}"
    async with sessions() as session:
        editor = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
        destination_id = await enabled_destination_id(session, channel_url)

    vault = CredentialVault.from_environment()
    token = provider_token("токен бота Telegram")
    chat_id = await discover_telegram_channel(channel_url, token)
    account = TelegramAccount(credential_id=uuid4(), channel_url=channel_url, chat_id=chat_id)
    async with sessions.begin() as session:
        current_editor = await command_editor(
            session, args.editor, Action.MANAGE_DESTINATIONS, lock=True
        )
        if current_editor.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подключения канала")
        if await enabled_destination_id(session, account.channel_url) != destination_id:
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


def register_cli(commands: CommandParsers) -> None:
    telegram = commands.add_parser("connect-telegram", help="Подготовить маршрут канала Telegram")
    telegram.add_argument("channel_url", help="Публичный адрес языкового канала из реестра")
    telegram.add_argument("--editor", required=True, help="Логин редактора для журнала")
    telegram.set_defaults(handler=_connect_telegram)
