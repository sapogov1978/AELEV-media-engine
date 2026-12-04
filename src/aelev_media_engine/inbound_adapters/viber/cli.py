import argparse
import json
from os import environ

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.cli_support import CommandParsers, command_editor, provider_token
from aelev_media_engine.inbound_adapters.viber.webhook import (
    confirm_viber_channel,
    register_viber_webhook,
    viber_callback_origin,
)
from aelev_media_engine.security.access import Action, AuthorizationError
from aelev_media_engine.security.credentials import CredentialVault


async def _connect_viber_webhook(
    args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]
) -> None:
    origin = viber_callback_origin(args.origin)
    async with sessions() as session:
        editor = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
    vault = CredentialVault.from_environment()
    configured = environ.get("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", "").strip()
    token = SecretStr(configured) if configured else provider_token("токен канала Viber")
    scope = await confirm_viber_channel(args.channel_name, token)
    async with sessions.begin() as session:
        current = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS, lock=True)
        if current.actor_id != editor.actor_id:
            raise AuthorizationError("Редактор изменился во время подключения канала")
        credential_id = await vault.store_or_reuse(
            session,
            scope,
            token,
            lock_name=f"viber:webhook:{scope.account}",
            actor_id=current.actor_id,
        )
    await register_viber_webhook(token, credential_id, origin=origin)
    print(json.dumps({"webhook": "registered", "credential_id": str(credential_id)}))


def register_cli(commands: CommandParsers) -> None:
    viber = commands.add_parser("connect-viber-webhook", help="Подключить webhook канала Viber")
    viber.add_argument("--origin", required=True, help="Основной HTTPS-адрес Media Engine")
    viber.add_argument("--channel-name", required=True, help="Название канала из Viber")
    viber.add_argument("--editor", required=True, help="Логин редактора для журнала")
    viber.set_defaults(handler=_connect_viber_webhook)
