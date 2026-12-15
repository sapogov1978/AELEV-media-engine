import base64
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_api import _editorial_token
from test_editorial_fact_check import Checker
from test_editorial_translation import TranslationFixture
from test_publication_targets import (
    Sessions,
    _choose,
    _confirm,
    _platform,
    _register,
    _release_photo,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine import jobs
from aelev_media_engine.adapters.telegram.formatting import render_telegram_post
from aelev_media_engine.adapters.viber.control import viber_control_text
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings, _store_event
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.publication.registry import list_platform_adapters
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.models import Credential, Role

_PACKAGE = """
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr, TypeAdapter

from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    read_accounts,
)
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault

KEY = "registry-fixture.v1"
POSTS = {}


def scope(url):
    return CredentialScope.for_hashed_account(KEY, url, "publish")


@dataclass(frozen=True)
class Account:
    credential_id: UUID
    url: str


async def prepare(session, vault, actor_id, url, fields):
    key = await vault.store(session, scope(url), fields["token"], actor_id=actor_id)
    options = {"url": url}
    if "statistics_key" in fields:
        access = CredentialScope.for_hashed_account(KEY, url, "read_metrics")
        secret = SecretStr(
            fields["statistics_account"].get_secret_value() + ":" +
            fields["statistics_key"].get_secret_value()
        )
        ref = await vault.store(session, access, secret, actor_id=actor_id)
        options["statistics_credential_id"] = str(ref)
    return PreparedAccount(key, options)


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=KEY,
    fields=(
        CredentialField("token", "Токен"),
        CredentialField("statistics_key", "Ключ статистики", purpose="analytics"),
        CredentialField("statistics_account", "Аккаунт статистики", purpose="analytics"),
    ),
    analytics=(AnalyticsCapability("Охват", "separate"),),
    prepare=prepare,
    matches_destination=lambda url: urlsplit(url).hostname == "registry.test",
)


class Publisher:
    def __init__(self, sessions, vault, account):
        self.sessions = sessions
        self.vault = vault
        self.account = account

    def permits_target(self, request):
        return request.destination_url == self.account.url

    def supports_content(self, request):
        return request.image is not None

    async def publish(self, request):
        async with self.sessions() as session:
            token = await self.vault.resolve(
                session, self.account.credential_id, scope(self.account.url),
            )
        expected = "test-english-token" if request.language.value == "en" else "test-shared-token"
        assert token.get_secret_value() == expected
        assert request.attempt_id not in POSTS
        POSTS[request.attempt_id] = request.destination_url, request.title, request.text
        return ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url,
            state="accepted", provider_reference=str(request.attempt_id),
        )

    async def lookup(self, request, provider_reference):
        assert str(request.attempt_id) == provider_reference
        assert POSTS[request.attempt_id] == (request.destination_url, request.title, request.text)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=provider_reference,
            provider_post_id=provider_reference,
        )


def validate(title, text):
    if len(text) > 50:
        raise ValueError("Текст контрольного поста длиннее 50 знаков")
    return text


def load_publication(sessions, image_storage, *, stored_accounts=()):
    # В тесте ошибка файла проверяет сохранение рабочего набора адаптеров.
    read_accounts("AELEV_MEDIA_HOT_ADAPTER_TEST", TypeAdapter(list[str]))
    accounts = TypeAdapter(list[Account]).validate_python(list(stored_accounts))
    if not accounts:
        return None
    vault = CredentialVault.from_environment()
    adapter = AccountPublishers(
        KEY,
        {str(account.credential_id): Publisher(sessions, vault, account) for account in accounts},
    )
    return PublicationIntegration(
        key=KEY, control=adapter, automatic=adapter, validate_control=validate,
    )
"""

_ACCOUNT_SETUP = """
from aelev_media_engine.adapters.publication import CredentialField, PublicationAccountSetup


async def uncalled_prepare(session, vault, actor_id, url, fields):
    raise AssertionError("Binding an adapter without credentials must not prepare an account")


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="request-fixture",
    fields=(CredentialField("token", "Токен"),),
    prepare=uncalled_prepare,
    matches_destination=lambda url: url.startswith("https://t.me/overlap_"),
)
"""


def test_catalog_limits_match_the_payload_accepted_by_each_adapter() -> None:
    editor = Principal(uuid4(), "editor", None, frozenset({Role.EDITOR}))
    catalog = {item.key: item.model_dump(mode="json") for item in list_platform_adapters(editor)}
    assert catalog["telegram"]["text_limits"] == [
        {"field": "text", "maximum": 4096, "unit": "utf16_units"},
        {"field": "caption", "maximum": 1024, "unit": "utf16_units"},
    ]
    for rule in catalog["telegram"]["text_limits"]:
        photo = rule["field"] == "caption"
        # Title, paragraph breaks and tag take eight UTF-16 units together.
        body = "📈" * ((rule["maximum"] - 8) // 2)
        assert render_telegram_post(title="Hi", text=body, tags=["#x"], has_photo=photo)
        assert (
            render_telegram_post(title="Hi", text=body + "!", tags=["#x"], has_photo=photo) is None
        )

    assert catalog["viber"]["text_limits"] == [
        {"field": "text", "maximum": 7000, "unit": "code_points"},
        {"field": "caption", "maximum": 768, "unit": "code_points"},
    ]
    body = "📈" * 6995
    assert len(viber_control_text("A", body)) == 7000
    with pytest.raises(ValueError):
        viber_control_text("A", body + "!")


def test_publication_adapters_load_without_provider_input_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AELEV_MEDIA_ADAPTERS_DIR", raising=False)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib.abc import MetaPathFinder


class BlockProviderInputs(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith((
            'aelev_media_engine.inbound_adapters',
            'aelev_media_engine.source_adapters.telegram',
            'aelev_media_engine.provider_clients',
        )):
            raise ImportError(fullname)


sys.meta_path.insert(0, BlockProviderInputs())
from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.adapters.publication import account_setups

assert set(account_setups()) == {
    'facebook', 'linkedin', 'reddit', 'telegram',
    'threads', 'viber', 'whatsapp', 'x',
}
assert len(list(adapter_modules('cli'))) == 2
""",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.postgres
async def test_adapter_requests_follow_enabled_platforms_and_survive_restart(
    migrated_schema: Settings,
    database_sessions: Sessions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages = tmp_path / "plugins"
    package = packages / "request_fixture"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "integration.py").write_text(_ACCOUNT_SETUP, encoding="utf-8")
    monkeypatch.setenv("AELEV_MEDIA_ADAPTERS_DIR", str(packages))

    settings = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    channels_path = "/api/v1/channels"
    queue_path = channels_path + "/adapter-requests"
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        assert (await client.get(queue_path)).status_code == 401
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        author = await _editorial_token(client, "adapter-request-author")
        assert (await client.get(queue_path, headers=author)).status_code == 403
        initial = await client.get(queue_path)
        assert initial.status_code == 200 and initial.json() == []

        def supported_platform(name: str, url: str) -> dict[str, object]:
            return {
                "name": name,
                "destinations": [
                    {"language": "ru", "url": url},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            }

        telegram = await _register(
            client, supported_platform("Новости", "https://t.me/FixtureChannel")
        )
        assert telegram["adapter"] == "telegram"
        viber = await _register(
            client, supported_platform("Объявления", "https://invite.viber.com/?g2=demo1234")
        )
        assert viber["adapter"] == "viber"
        ambiguous = await _register(
            client, supported_platform("Два адаптера", "https://t.me/overlap_channel")
        )
        assert ambiguous["adapter"] is None
        assert all(
            not item["credentials_configured"]
            for platform in (telegram, viber)
            for item in platform["destinations"]
        )

        async with database_sessions.begin() as session:
            legacy = await session.get(Platform, UUID(telegram["id"]))
            assert legacy is not None
            legacy.adapter_key = None
            destination = next(item for item in legacy.destinations if item.enabled)
            route = await propose_control_route(
                session,
                destination.id,
                adapter_key="telegram",
                credential_ref="legacy-telegram",
                now=utc_now(),
            )
        assert (await client.get(queue_path)).json() == []

        pending_payload = _platform("Новая площадка", "pending")
        for destination in pending_payload["destinations"]:
            destination["enabled"] = destination["language"] != "sr-Latn"
        pending = await _register(client, pending_payload)
        no_targets = _platform("Площадка без назначений", "empty")
        for destination in no_targets["destinations"]:
            destination["enabled"] = False
        await _register(client, no_targets)
        await _register(client, {**_platform("Отключённая площадка", "disabled"), "enabled": False})
        expected = {
            pending["id"]: {
                "platform_id": pending["id"],
                "name": pending["name"],
                "version": pending["version"],
                "destinations": [
                    {"language": language, "url": f"https://pending.test/{language}"}
                    for language in ("en", "ru")
                ],
            },
        }
        queued = await client.get(queue_path)
        assert queued.status_code == 200, queued.text
        assert {item["platform_id"]: item for item in queued.json()} == expected

    restarted = create_app(settings)
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url="https://editorial.test"
        ) as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        kept = await client.get(queue_path)
        assert kept.status_code == 200, kept.text
        assert {item["platform_id"]: item for item in kept.json()} == expected
        platforms = (await client.get(channels_path)).json()
        [legacy_view] = [item for item in platforms if item["id"] == telegram["id"]]
        assert legacy_view["adapter"] == "telegram"
        assert legacy_view["version"] == telegram["version"]
        legacy_route = await client.get(f"{channels_path}/control-routes/{route.id}")
        assert legacy_route.status_code == 200 and legacy_route.json()["current"]
        available = await client.get(channels_path + "/adapters")
        assert available.status_code == 200, available.text
        assert "request-fixture" in {item["key"] for item in available.json()}
        attached = await client.put(
            f"{channels_path}/{pending['id']}",
            headers=csrf(client),
            json={
                **pending_payload,
                "expected_version": pending["version"],
                "adapter": "request-fixture",
            },
        )
        assert attached.status_code == 200, attached.text
        assert attached.json()["adapter"] == "request-fixture"
        remaining = await client.get(queue_path)
        assert remaining.status_code == 200 and remaining.json() == []


@pytest.mark.postgres
async def test_inbound_deduplicates_events_for_new_adapter_key(database_sessions: Sessions) -> None:
    event = (database_sessions, "registry-fixture.v1", "fixture-01", "ready", b"{}", utc_now())
    assert await _store_event(*event)
    assert not await _store_event(*event)


@pytest.mark.postgres
async def test_added_platform_dispatches_through_installed_adapter(
    migrated_schema: Settings,
    database_sessions: Sessions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages = tmp_path / "plugins"
    settings = tmp_path / "settings"
    packages.mkdir()
    settings.mkdir()
    monkeypatch.setenv("AELEV_MEDIA_ADAPTERS_DIR", str(packages))
    monkeypatch.setenv("AELEV_MEDIA_ADAPTER_CONFIG_DIR", str(settings))
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": base64.b64encode(bytes(32)).decode()}),
    )
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    inbound = InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1)
    app = create_app(
        configured,
        inbound_settings=inbound,
        fact_check_provider=Checker(),
        translation_provider=TranslationFixture(),
    )
    channels = "/api/v1/channels"
    requests = f"{channels}/adapter-requests"
    key = "registry-fixture.v1"
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        payload = _platform("Новая площадка", "registry")
        for item in payload["destinations"]:
            item["enabled"] = item["language"] in {"ru", "en"}
        platform = await _register(client, payload)
        queued = await client.get(requests)
        assert queued.status_code == 200 and queued.json()[0]["platform_id"] == platform["id"]
        assert key not in {
            item["key"] for item in (await client.get(f"{channels}/adapters")).json()
        }

        created = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "text": "Отчёт содержит сведения о рынке.",
                "url": "https://origin.test/report",
                "material_language": "en",
                "release_languages": ["ru", "en"],
                "published_at": utc_now().isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        await _release_photo(client, database_sessions, draft_id)
        review = f"/api/v1/content/{draft_id}/review"
        delivery = f"/api/v1/distribution/{draft_id}/automatic"
        await _tick(client)
        for stage in ("original", "localized"):
            snapshot = (await client.get(review)).json()
            assert snapshot["stage"] == stage
            accepted = await client.post(
                review,
                headers=csrf(client),
                json={
                    "expected_version": snapshot["version"],
                    "expected_review_token": snapshot["review_token"],
                    "decision": "accepted",
                },
            )
            assert accepted.status_code == 200, accepted.text
            if stage == "original":
                await _tick(client)
                await _tick(client)
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        assert preview["blocker"] == "automatic_route_unavailable"
        approval = await _confirm(client, draft_id, preview["preview_token"])
        await _tick(client)
        assert (await client.get(delivery)).json() == []

        package = packages / "registry_fixture"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "integration.py").write_text(_PACKAGE, encoding="utf-8")
        [adapter] = [
            item for item in (await client.get(f"{channels}/adapters")).json() if item["key"] == key
        ]
        assert adapter["display_name"] == key
        assert adapter["text_limits"] == []
        assert adapter["fields"][0]["name"] == "token"
        assert [item["purpose"] for item in adapter["fields"]] == [
            "publication",
            "analytics",
            "analytics",
        ]
        assert adapter["analytics"] == [{"label": "Охват", "access": "separate", "details": None}]
        assert (await client.get(requests)).json() == []
        await _tick(client)
        [detected] = (await client.get(channels)).json()
        assert detected["id"] == platform["id"]
        assert detected["adapter"] == key
        assert detected["version"] == platform["version"]
        path = f"{channels}/{platform['id']}"
        account_data = {
            **payload,
            "expected_version": platform["version"],
            "credential_mode": "separate",
            "destinations": [
                {
                    **item,
                    "credentials": {
                        "token": "test-english-token",
                        "statistics_key": "test-statistics-token",
                    },
                }
                if item["language"] == "en"
                else {**item, "credentials": {"token": "test-shared-token"}}
                if item["language"] == "ru"
                else item
                for item in payload["destinations"]
            ],
        }
        incomplete = await client.put(path, headers=csrf(client), json=account_data)
        assert incomplete.status_code == 422, incomplete.text
        english = next(item for item in account_data["destinations"] if item["language"] == "en")
        english["credentials"]["statistics_account"] = "metrics-account"
        saved = await client.put(path, headers=csrf(client), json=account_data)
        assert saved.status_code == 200, saved.text
        assert "test-shared-token" not in saved.text and "test-english-token" not in saved.text
        assert "test-statistics-token" not in saved.text and "metrics-account" not in saved.text
        async with database_sessions() as session:
            record = (
                await session.scalars(
                    select(Credential).where(Credential.operation == "read_metrics")
                )
            ).one()
            access = CredentialScope.for_hashed_account(key, english["url"], "read_metrics")
            secret = await CredentialVault.from_environment().resolve(session, record.id, access)
            assert secret.get_secret_value() == "metrics-account:test-statistics-token"
        assert (await client.get(requests)).json() == []
        destinations = {
            item["language"]: item for item in saved.json()["destinations"] if item["enabled"]
        }
        assert all(item["credentials_configured"] for item in destinations.values())
        paths = {
            language: f"{channels}/control-routes/{item['control_route_id']}"
            for language, item in destinations.items()
        }

        config = settings / "AELEV_MEDIA_HOT_ADAPTER_TEST.json"
        # Ошибка новой конфигурации не отключает действующую версию.
        config.write_text("{", encoding="utf-8")
        await _tick(client)
        assert (await client.get(delivery)).json() == []
        started: set[str] = set()
        for language in ("ru", "en"):
            path = paths[language]
            route = (await client.get(path)).json()
            assert route["current"] and route["qualified_at"] is None
            data = {
                "expected_route_token": route["route_token"],
                "title": "Проверка",
                "text": "Проверка адаптера",
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            }
            invalid = await client.post(
                f"{path}/approvals", headers=csrf(client), json={**data, "text": "x" * 51}
            )
            assert invalid.status_code == 422, invalid.text
            approved = await client.post(f"{path}/approvals", headers=csrf(client), json=data)
            assert approved.status_code == 200, approved.text
            result_path = f"{path}/approvals/{approved.json()['id']}"
            await _tick(client)
            assert (await client.get(result_path)).json()["attempt_state"] == "accepted"
            assert (await client.get(path)).json()["qualified_at"] is None
            assert {
                item["destination_id"] for item in (await client.get(delivery)).json()
            } == started
            await _tick(client)
            assert (await client.get(result_path)).json()["attempt_state"] == "published"
            assert (await client.get(path)).json()["qualified_at"] is not None
            if not started:
                preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
                urgent = await client.post(
                    f"/api/v1/approvals/{draft_id}/urgent",
                    headers=csrf(client),
                    json={"expected_preview_token": preview["preview_token"]},
                )
                assert urgent.status_code == 200, urgent.text
            await _tick(client)
            await _tick(client)
            started.add(destinations[language]["id"])
            sent = (await client.get(delivery)).json()
            assert len(sent) == len(started)
            assert {item["destination_id"] for item in sent} == started
            assert all(
                item["attempt_state"] == "published"
                and item["send_number"] == 1
                and item["approval_id"] == approval["id"]
                for item in sent
            )
        config.unlink()

    restarted = create_app(configured, inbound_settings=inbound)
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url="https://editorial.test"
        ) as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        assert (await client.get(requests)).json() == []
        await _tick(client)
        assert (await client.get(delivery)).json() == sent
        for path in paths.values():
            assert (await client.get(path)).json()["qualified_at"] is not None
