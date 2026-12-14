import argparse
import asyncio
import base64
import json
from dataclasses import replace
from secrets import token_bytes, token_urlsafe
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import Sessions, _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine import cli_support
from aelev_media_engine.adapters.telegram import cli
from aelev_media_engine.adapters.telegram import integration as telegram_integration
from aelev_media_engine.adapters.telegram.publisher import TelegramAccount
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryRequest,
    PublicationURLVerifier,
)
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.publication.models import Destination, Platform, PublicationAccountBinding
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.publication.registry import PlatformNotFound
from aelev_media_engine.publication.schemas import DestinationView, PlatformView
from aelev_media_engine.security.access import AuthorizationError
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.models import Credential, SecurityAudit

_CHANNEL = "https://t.me/fixtureeditor"
_MIXED_CASE_CHANNEL = "https://t.me/FixtureEditor"
_CHAT_ID = -1_001_234_567_890
_CHANNELS_ENV = "AELEV_MEDIA_TELEGRAM_CHANNELS_JSON"
_VIBER_ENV = "AELEV_MEDIA_VIBER_CHANNELS_JSON"


@pytest.fixture
def vault_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    key = base64.b64encode(token_bytes(32)).decode()
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"fixture": key}))
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "fixture")
    monkeypatch.delenv(_CHANNELS_ENV, raising=False)
    monkeypatch.delenv(_VIBER_ENV, raising=False)


def test_runtime_separates_control_and_automatic_adapters(
    monkeypatch: pytest.MonkeyPatch, vault_settings: None
) -> None:
    sessions = async_sessionmaker[AsyncSession]()
    empty = configure_publication_runtime(sessions, {})
    assert not empty.control_adapter_keys
    assert not empty.automatic_adapter_keys
    assert set(empty.metrics_providers) == {"telegram"}
    assert set(empty.handlers) == {METRICS_COLLECTION_KIND}
    credential_id = uuid4()
    telegram_configuration = {
        "credential_id": str(credential_id),
        "channel_url": _CHANNEL,
        "chat_id": _CHAT_ID,
    }
    monkeypatch.setenv(_CHANNELS_ENV, json.dumps([telegram_configuration]))
    monkeypatch.setenv(
        _VIBER_ENV,
        json.dumps(
            [
                {
                    "credential_id": str(uuid4()),
                    "channel_url": "https://invite.viber.com/?g2=ControlTest0123",
                    "channel_id": "pa:123",
                }
            ]
        ),
    )
    configured = configure_publication_runtime(sessions, {})
    assert configured.control_adapter_keys == {"telegram", "viber"}
    assert configured.automatic_adapter_keys == {"telegram", "viber"}
    assert set(configured.handlers) == {
        CONTROL_DELIVERY_KIND,
        AUTOMATIC_DELIVERY_KIND,
        METRICS_COLLECTION_KIND,
    }
    adapter = configured.automatic_adapters["telegram"]
    assert isinstance(adapter, PublicationURLVerifier)
    request = AutomaticDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_id=uuid4(),
        destination_url=_CHANNEL,
        language=Language.EN,
        credential_ref=str(credential_id),
        title=None,
        text="Текст.",
    )
    assert adapter.permits_target(request)
    assert not adapter.permits_target(replace(request, destination_url=_MIXED_CASE_CHANNEL))
    assert not adapter.permits_target(replace(request, credential_ref=str(uuid4())))
    assert adapter.supports_content(request)
    same_username = {
        **telegram_configuration,
        "credential_id": str(uuid4()),
        "channel_url": _CHANNEL,
        "chat_id": _CHAT_ID - 1,
    }
    monkeypatch.setenv(_CHANNELS_ENV, json.dumps([telegram_configuration, same_username]))
    with pytest.raises(ValueError, match="Каналы Telegram"):
        configure_publication_runtime(sessions, {})


async def _registered_channel(client: AsyncClient) -> tuple[UUID, PlatformView]:
    owner = UUID(await create_owner(client))
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(
        client,
        {
            "name": "Telegram",
            "destinations": [
                {"language": "en", "url": _MIXED_CASE_CHANNEL},
                {"language": "ru", "url": None, "enabled": False},
                {"language": "sr-Latn", "url": None, "enabled": False},
            ],
        },
    )
    view = PlatformView.model_validate(platform)
    assert {item.language: (item.url, item.enabled) for item in view.destinations} == {
        Language.EN: (_CHANNEL, True),
        Language.RU: (None, False),
        Language.SR_LATN: (None, False),
    }
    return owner, view


@pytest.mark.postgres
async def test_platform_credential_modes_inherit_shared_access_and_reject_a_mix(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    vault_settings: None,
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    shared = token_urlsafe(24)
    individual = token_urlsafe(24)
    second = "https://t.me/fixture_russian"
    checked: list[tuple[str, str]] = []

    async def discover(url: str, token: SecretStr) -> int:
        checked.append((url, token.get_secret_value()))
        return _CHAT_ID - (url == second)

    monkeypatch.setattr(telegram_integration, "discover_telegram_channel", discover)
    destinations: list[dict[str, object]] = [
        {"language": "en", "url": _CHANNEL},
        {"language": "ru", "url": second, "enabled": False},
        {"language": "sr-Latn", "enabled": False},
    ]
    data = {"name": "Telegram", "adapter": "telegram", "destinations": destinations}
    created = await _register(editorial_client, {**data, "credentials": {"token": shared}})
    assert created["credential_mode"] == "shared"
    assert created["shared_credentials_configured"] and created["shared_credential_fields"] == [
        "token"
    ]
    assert shared not in json.dumps(created)
    assert checked == [(_CHANNEL, shared)]
    path = f"/api/v1/channels/{created['id']}"
    async with database_sessions() as session:
        platform = await session.get_one(Platform, UUID(created["id"]))
        original_shared = platform.shared_credential_id
        assert original_shared is not None
        template = await session.get_one(Credential, original_shared)
        assert template.ciphertext and shared.encode() not in template.ciphertext
        [binding] = list(await session.scalars(select(PublicationAccountBinding)))
        original_account = binding.credential_id

    destinations[1]["enabled"] = True
    enabled = await editorial_client.put(
        path, headers=csrf(editorial_client), json={**data, "expected_version": created["version"]}
    )
    assert enabled.status_code == 200, enabled.text
    proof = enabled.json()
    assert checked == [(_CHANNEL, shared), (second, shared)]
    assert all(item["credentials_configured"] for item in proof["destinations"] if item["enabled"])
    first_route = created["destinations"][0]["control_route_id"]
    assert first_route and proof["destinations"][0]["control_route_id"] == first_route
    replacement = token_urlsafe(24)
    rotated_common = await editorial_client.put(
        path,
        headers=csrf(editorial_client),
        json={**data, "expected_version": proof["version"], "credentials": {"token": replacement}},
    )
    assert rotated_common.status_code == 200, rotated_common.text
    proof = rotated_common.json()
    assert proof["destinations"][0]["control_route_id"] != first_route
    assert replacement not in rotated_common.text
    assert checked[-2:] == [(_CHANNEL, replacement), (second, replacement)]

    separate_targets: list[dict[str, object]] = [
        destinations[0],
        {**destinations[1], "credentials": {"token": individual}},
        destinations[2],
    ]
    separate = {
        **data,
        "expected_version": proof["version"],
        "credential_mode": "separate",
        "destinations": separate_targets,
    }
    collision = await editorial_client.put(
        path, headers=csrf(editorial_client), json={**separate, "credentials": {"token": shared}}
    )
    assert collision.status_code == 422
    assert "общий доступ или доступ по языкам" in collision.json()["detail"]
    assert len(checked) == 4

    switched = await editorial_client.put(path, headers=csrf(editorial_client), json=separate)
    assert switched.status_code == 200, switched.text
    assert individual not in switched.text and shared not in switched.text
    result = switched.json()
    assert result["credential_mode"] == "separate"
    assert not result["shared_credentials_configured"]
    assert checked[-1] == (second, individual)
    assert [
        item["language"] for item in result["destinations"] if item["credentials_configured"]
    ] == ["ru"]
    [russian] = [item for item in result["destinations"] if item["language"] == "ru"]
    assert russian["credential_fields"] == ["token"]
    untouched = await editorial_client.put(
        path,
        headers=csrf(editorial_client),
        json={**data, "expected_version": result["version"]},
    )
    assert untouched.status_code == 200 and untouched.json() == result
    assert len(checked) == 5
    async with database_sessions() as session:
        template = await session.get_one(Credential, original_shared)
        previous = await session.get_one(Credential, original_account)
        assert template.revoked_at is not None and template.ciphertext is None
        assert previous.revoked_at is None and previous.ciphertext

    switched_back = await editorial_client.put(
        path,
        headers=csrf(editorial_client),
        json={**data, "expected_version": result["version"], "credential_mode": "shared"},
    )
    assert switched_back.status_code == 200, switched_back.text
    assert not any(item["credentials_configured"] for item in switched_back.json()["destinations"])


@pytest.mark.postgres
async def test_access_mode_migration_preserves_existing_account_binding(
    postgres_schema: Settings,
) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0043_actor_telegram_username")
    engine = create_engine(postgres_schema)
    sessions = create_sessions(engine)
    platform_id, empty_id, legacy_id, destination_id, legacy_target = (uuid4() for _ in range(5))
    vault = CredentialVault({"fixture": bytes(32)}, "fixture")
    account = TelegramAccount(uuid4(), _CHANNEL, _CHAT_ID)
    token = SecretStr(token_urlsafe(24))
    try:
        async with sessions.begin() as session:
            for identifier, name in (
                (platform_id, "Подключена"),
                (empty_id, "Новая"),
                (legacy_id, "Старый маршрут"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO publication_platforms"
                        " (id, name, enabled, version, adapter_key)"
                        " VALUES (:id, :name, true, 1, 'telegram')"
                    ),
                    {"id": identifier, "name": name},
                )
            for target_id, owner_id in ((destination_id, platform_id), (legacy_target, legacy_id)):
                await session.execute(
                    text(
                        "INSERT INTO publication_destinations"
                        " (id, platform_id, language, url, enabled)"
                        " VALUES (:id, :platform, 'en', :url, true)"
                    ),
                    {"id": target_id, "platform": owner_id, "url": account.channel_url},
                )
            credential_id = await vault.store(session, account.scope, token)
            await session.execute(
                text(
                    "INSERT INTO publication_account_bindings"
                    " (credential_id, destination_id, adapter_key, destination_url,"
                    " version, options)"
                    " VALUES (:credential, :destination, 'telegram', :url, 1, '{}')"
                ),
                {"credential": credential_id, "destination": destination_id, "url": _CHANNEL},
            )
            await session.execute(
                insert(ControlRoute).values(
                    id=uuid4(),
                    destination_id=legacy_target,
                    version=1,
                    platform_version=1,
                    destination_url=_CHANNEL,
                    language=Language.EN,
                    adapter_key="telegram",
                    credential_ref=str(credential_id),
                    proposed_at=utc_now(),
                )
            )
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        async with sessions() as session:
            migrated = await session.get_one(Platform, platform_id)
            empty = await session.get_one(Platform, empty_id)
            legacy = await session.get_one(Platform, legacy_id)
            binding = await session.get_one(PublicationAccountBinding, credential_id)
            assert migrated.credential_mode == "separate" and empty.credential_mode == "shared"
            assert legacy.credential_mode == "separate" and legacy.version == 1
            assert migrated.version == 1 and binding.destination_id == destination_id
            assert binding.credential_generation == migrated.credential_generation
            resolved = await vault.resolve(session, binding.credential_id, account.scope)
            assert resolved == token
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_connect_telegram_discovers_id_and_saves_encrypted_proposed_route(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    vault_settings: None,
) -> None:
    owner, platform = await _registered_channel(editorial_client)
    target = next(item.id for item in platform.destinations if item.language == Language.EN)
    unconfigured_activation = await editorial_client.put(
        f"/api/v1/channels/{platform.id}",
        headers=csrf(editorial_client),
        json={
            "name": platform.name,
            "expected_version": platform.version,
            "destinations": [
                {
                    "language": item.language,
                    "url": item.url,
                    "enabled": item.enabled or item.language == Language.RU,
                }
                for item in platform.destinations
            ],
        },
    )
    assert unconfigured_activation.status_code == 422
    token = token_urlsafe(24)
    requested: list[str] = []
    prompts: list[str] = []

    def hidden_input(prompt: str) -> str:
        prompts.append(prompt)
        return token

    async def discover(url: str, candidate: SecretStr) -> int:
        assert candidate.get_secret_value() == token
        requested.append(url)
        return _CHAT_ID

    monkeypatch.setattr(cli_support, "getpass", hidden_input)
    monkeypatch.setattr(cli, "discover_telegram_channel", discover)
    with pytest.raises(AuthorizationError):
        await cli._connect_telegram(
            argparse.Namespace(channel_url=_CHANNEL, editor="missing"), database_sessions
        )
    assert not prompts and not requested
    await cli._connect_telegram(
        argparse.Namespace(channel_url=_MIXED_CASE_CHANNEL, editor="owner"), database_sessions
    )
    assert len(prompts) == 1 and requested == [_CHANNEL]
    output = capsys.readouterr()
    assert token not in output.out + output.err
    result = json.loads(output.out)
    account = TelegramAccount(
        credential_id=UUID(result["account"]["credential_id"]),
        channel_url=result["account"]["channel_url"],
        chat_id=result["account"]["chat_id"],
    )
    assert set(result) == {"route_id", "account"}
    assert (account.channel_url, account.chat_id) == (_CHANNEL, _CHAT_ID)
    async with database_sessions() as session:
        route = await session.get_one(ControlRoute, UUID(result["route_id"]))
        assert route.destination_id == target and route.destination_url == _CHANNEL
        assert route.adapter_key == "telegram" and route.qualified_at is None
        assert route.credential_ref == str(account.credential_id)
        credential = await session.get_one(Credential, account.credential_id)
        assert credential.ciphertext is not None and token.encode() not in credential.ciphertext
        vault = CredentialVault.from_environment()
        assert (
            await vault.resolve(session, account.credential_id, account.scope)
        ).get_secret_value() == token
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(
                session, account.credential_id, replace(account, chat_id=_CHAT_ID - 1).scope
            )
        audit = await session.scalar(
            select(SecurityAudit).where(SecurityAudit.subject_id == account.credential_id)
        )
        assert audit is not None and (audit.actor_id, audit.action) == (owner, "credential.stored")


@pytest.mark.postgres
async def test_connect_telegram_refuses_changed_registry_after_discovery(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    vault_settings: None,
) -> None:
    _, platform = await _registered_channel(editorial_client)
    target = next(item.id for item in platform.destinations if item.language == Language.EN)
    monkeypatch.setattr(cli_support, "getpass", lambda _prompt: token_urlsafe(24))

    async def discover(_url: str, _token: SecretStr) -> int:
        async with database_sessions.begin() as session:
            await session.execute(
                update(Destination)
                .where(Destination.id == target)
                .values(url="https://t.me/fixture_changed")
            )
        return _CHAT_ID

    monkeypatch.setattr(cli, "discover_telegram_channel", discover)
    with pytest.raises(PlatformNotFound, match="языковой аккаунт"):
        await cli._connect_telegram(
            argparse.Namespace(channel_url=_CHANNEL, editor="owner"), database_sessions
        )
    assert not capsys.readouterr().out
    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Credential)) == 0
        assert await session.scalar(select(func.count()).select_from(ControlRoute)) == 0


@pytest.mark.postgres
async def test_telegram_lane_migration_preserves_existing_destination_ids(
    editorial_client: AsyncClient, migrated_schema: Settings, database_sessions: Sessions
) -> None:
    await asyncio.to_thread(
        run_cli, migrated_schema, "alembic", "downgrade", "0029_provider_post_identity"
    )
    before = PlatformView(
        id=uuid4(),
        name="Telegram",
        enabled=True,
        version=1,
        destinations=[
            DestinationView(id=uuid4(), language=Language.EN, url=_CHANNEL, enabled=True),
            DestinationView(
                id=uuid4(), language=Language.RU, url="https://t.me/fixture_russian", enabled=False
            ),
            DestinationView(
                id=uuid4(),
                language=Language.SR_LATN,
                url="https://t.me/fixture_serbian",
                enabled=False,
            ),
        ],
    )
    async with database_sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO publication_platforms (id, name, enabled, version) "
                "VALUES (:id, :name, true, 1)"
            ),
            {"id": before.id, "name": before.name},
        )
        await session.execute(
            text(
                "INSERT INTO publication_destinations (id, platform_id, language, url, enabled) "
                "VALUES (:id, :platform_id, :language, :url, :enabled)"
            ),
            [
                {
                    "platform_id": before.id,
                    **item.model_dump(include={"id", "language", "url", "enabled"}),
                }
                for item in before.destinations
            ],
        )
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "upgrade", "head")
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    records = await editorial_client.get("/api/v1/channels")
    assert records.status_code == 200
    assert PlatformView.model_validate(records.json()[0]) == before

    updated = await editorial_client.put(
        f"/api/v1/channels/{before.id}",
        headers=csrf(editorial_client),
        json={
            "name": before.name,
            "expected_version": before.version,
            "destinations": [
                {
                    "language": item.language,
                    "url": item.url if item.enabled else None,
                    "enabled": item.enabled,
                }
                for item in before.destinations
            ],
        },
    )
    assert updated.status_code == 200, updated.text
    after = PlatformView.model_validate(updated.json())
    assert {item.language: item.id for item in after.destinations} == {
        item.language: item.id for item in before.destinations
    }
    assert {item.language: item.url for item in after.destinations} == {
        Language.EN: _CHANNEL,
        Language.RU: None,
        Language.SR_LATN: None,
    }
