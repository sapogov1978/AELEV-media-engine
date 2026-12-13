import base64
import json
from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_publication_targets import Sessions
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.adapters.telegram import publisher
from aelev_media_engine.adapters.telegram.bot_api import TelegramMethod
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import PublicationAccountBinding
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import CredentialReference
from aelev_media_engine.security.models import Credential


@pytest.mark.postgres
@pytest.mark.parametrize("rotated_language", ["ru", "en", "sr-Latn"])
async def test_platform_credentials_prepare_routes_and_survive_restart(
    migrated_schema: Settings,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    rotated_language: str,
) -> None:
    monkeypatch.delenv("AELEV_MEDIA_TELEGRAM_CHANNELS_JSON", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_ADAPTER_CONFIG_DIR", raising=False)
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": base64.b64encode(bytes(32)).decode()}),
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    channels = {"ru": "fixture_ru", "en": "fixture_en", "sr-Latn": "fixture_sr"}
    tokens = {username: uuid4().hex for username in channels.values()}
    updated_tokens = {**tokens, channels[rotated_language]: uuid4().hex}
    chat_ids = {username: -1001 - index for index, username in enumerate(channels.values())}
    sends: list[tuple[int, str]] = []

    async def call_bot(
        method: TelegramMethod,
        parameters: Mapping[str, object],
        *,
        scope: CredentialScope,
        credential: CredentialReference | None = None,
        vault: CredentialVault | None = None,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        setup_token: SecretStr | None = None,
        attempt_id: UUID | None = None,
        photo: TelegramPhoto | None = None,
        report_refusal: bool = False,
    ) -> dict[str, object]:
        if method == "getMe":
            return {"id": 21, "is_bot": True}
        if method == "getChatMember":
            return {"status": "administrator", "can_post_messages": True}
        target = parameters["chat_id"]
        username = next(
            name for name, chat_id in chat_ids.items() if target in (f"@{name}", chat_id)
        )
        chat: dict[str, object] = {
            "id": chat_ids[username],
            "type": "channel",
            "username": username,
        }
        if method == "getChat":
            if setup_token is not None:
                assert setup_token.get_secret_value() in (
                    tokens[username],
                    updated_tokens[username],
                )
            return chat
        assert method == "sendMessage" and attempt_id is not None and photo is None
        assert report_refusal
        assert credential is not None and vault is not None and sessions is not None
        async with sessions() as session:
            token = await vault.resolve(
                session, credential.id, scope, expected_revision=credential.revision
            )
        sends.append((chat_ids[username], token.get_secret_value()))
        return {
            "chat": chat,
            "text": parameters["text"],
            "entities": parameters["entities"],
            "message_id": 42,
            "date": int(utc_now().timestamp()),
        }

    monkeypatch.setattr(publisher, "call_telegram_bot", call_bot)
    settings = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    inbound = InboundSettings(tick_secret=SecretStr(_TICK_SECRET))
    app = create_app(settings, inbound_settings=inbound)
    channels_path = "/api/v1/channels"
    destinations = [
        {"language": language, "url": f"https://t.me/{name}"} for language, name in channels.items()
    ]
    platform = {"name": "Telegram", "adapter": "telegram", "credential_mode": "separate"}
    first_credentials = [
        {**item, "credentials": {"token": tokens[channels[item["language"]]]}}
        for item in destinations
    ]
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        adapters = (await client.get(f"{channels_path}/adapters")).json()
        telegram = next(item for item in adapters if item["key"] == "telegram")
        assert any(field["name"] == "token" and field["secret"] for field in telegram["fields"])
        result = await client.post(
            channels_path,
            headers=csrf(client),
            json={**platform, "destinations": first_credentials},
        )
        assert result.status_code == 201, result.text
        assert all(token not in result.text for token in tokens.values())
        created = result.json()
        assert created["adapter"] == "telegram" and created["credential_mode"] == "separate"
        bound = {item["language"]: item for item in created["destinations"]}
        assert all(
            item["credentials_configured"] and item["control_route_id"] for item in bound.values()
        )
        assert sends == []

        async with database_sessions() as session:
            bindings = (await session.scalars(select(PublicationAccountBinding))).all()
            assert len(bindings) == 3 and len({item.credential_id for item in bindings}) == 3
            for binding in bindings:
                record = await session.get(Credential, binding.credential_id)
                assert record is not None and record.ciphertext
                assert all(token.encode() not in record.ciphertext for token in tokens.values())
                account = publisher.TelegramAccount(
                    binding.credential_id,
                    binding.destination_url,
                    chat_ids[binding.destination_url.rsplit("/", 1)[1]],
                )
                resolved = await CredentialVault.from_environment().resolve(
                    session, record.id, account.scope
                )
                assert resolved.get_secret_value() == tokens[account.username]

        replacement_destinations = [
            {**item, "credentials": {"token": updated_tokens[channels[rotated_language]]}}
            if item["language"] == rotated_language
            else item
            for item in destinations
        ]
        result = await client.put(
            f"{channels_path}/{created['id']}",
            headers=csrf(client),
            json={
                **platform,
                "name": "Каналы Telegram",
                "expected_version": created["version"],
                "destinations": replacement_destinations,
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["name"] == "Каналы Telegram"
        assert result.json()["version"] == created["version"] + 1
        stale = await client.put(
            f"{channels_path}/{created['id']}",
            headers=csrf(client),
            json={
                **platform,
                "expected_version": created["version"],
                "destinations": first_credentials,
            },
        )
        assert stale.status_code == 409
        updated = {item["language"]: item for item in result.json()["destinations"]}
        assert all(token not in result.text for token in updated_tokens.values())
        for language in channels:
            changed = updated[language]["control_route_id"] != bound[language]["control_route_id"]
            assert changed == (language == rotated_language)

    restarted = create_app(settings, inbound_settings=inbound)
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url="https://editorial.test"
        ) as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        for language in channels:
            path = f"{channels_path}/control-routes/{updated[language]['control_route_id']}"
            route = await client.get(path)
            assert route.status_code == 200, route.text
            response = await client.post(
                f"{path}/approvals",
                headers=csrf(client),
                json={
                    "expected_route_token": route.json()["route_token"],
                    "title": "Проверка",
                    "text": "Проверка языкового назначения",
                    "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
                },
            )
            assert response.status_code == 200, response.text
        await _tick(client)
        assert dict(sends) == {
            chat_id: updated_tokens[username] for username, chat_id in chat_ids.items()
        }
        assert len(sends) == 3
