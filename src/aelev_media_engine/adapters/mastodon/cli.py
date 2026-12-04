import argparse
import json
from dataclasses import asdict, replace
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.mastodon.publisher import MASTODON_ADAPTER_KEY, MastodonAccount
from aelev_media_engine.cli_support import CommandParsers, command_editor, provider_token
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.models import Destination
from aelev_media_engine.publication.registry import PlatformNotFound
from aelev_media_engine.security.access import Action
from aelev_media_engine.security.credentials import CredentialVault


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
    token = provider_token("OAuth-токен Mastodon")
    async with sessions.begin() as session:
        editor = await command_editor(session, args.editor, Action.MANAGE_DESTINATIONS)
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


def register_cli(commands: CommandParsers) -> None:
    mastodon = commands.add_parser("connect-mastodon", help="Подготовить маршрут аккаунта Mastodon")
    mastodon.add_argument("account_url", help="HTTPS-адрес языкового аккаунта из реестра")
    mastodon.add_argument("--account-id", required=True, help="ID владельца из Mastodon")
    mastodon.add_argument("--editor", required=True, help="Логин редактора для журнала")
    mastodon.add_argument("--max-characters", type=int, default=500)
    mastodon.set_defaults(handler=_connect_mastodon)
