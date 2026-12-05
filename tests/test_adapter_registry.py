import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_api import _author
from test_publication_targets import Sessions, _approve_texts, _new_draft, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings, _store_event
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND

_PACKAGE = """
from pydantic import TypeAdapter

from aelev_media_engine.adapters.publication import PublicationIntegration, read_accounts
from aelev_media_engine.publication.control_transport import ControlObservation


class Publisher:
    def __init__(self, destinations):
        self.destinations = destinations

    def permits_target(self, request):
        return request.destination_url in self.destinations

    def supports_content(self, request):
        return request.image is None

    async def publish(self, request):
        return ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url,
            state="accepted", provider_reference=str(request.attempt_id),
        )

    async def lookup(self, request, provider_reference):
        return ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url,
            state="published", provider_reference=provider_reference, provider_post_id="fixture",
        )


def validate(title, text):
    if len(text) > 50:
        raise ValueError("Текст контрольного поста длиннее 50 знаков")
    return text


def load_publication(sessions, image_storage):
    destinations = read_accounts("AELEV_MEDIA_HOT_ADAPTER_TEST", TypeAdapter(list[str]))
    if not destinations:
        return None
    adapter = Publisher(destinations)
    return PublicationIntegration(
        key="registry-fixture.v1", control=adapter, automatic=adapter, validate_control=validate,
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
)
"""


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

assert set(account_setups()) == {'telegram', 'viber'}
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
    migrated_schema: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
        author = await _author(client, "adapter-request-author")
        assert (await client.get(queue_path, headers=author)).status_code == 403
        initial = await client.get(queue_path)
        assert initial.status_code == 200 and initial.json() == []

        pending_payload = _platform("Новая площадка", "pending")
        for destination in pending_payload["destinations"]:
            destination["enabled"] = destination["language"] != "sr-Latn"
        pending = await _register(client, pending_payload)
        no_targets = _platform("Площадка без назначений", "empty")
        for destination in no_targets["destinations"]:
            destination["enabled"] = False
        inactive = await _register(client, no_targets)
        await _register(client, {**_platform("Отключённая площадка", "disabled"), "enabled": False})
        expected_inactive = {
            "platform_id": inactive["id"],
            "name": inactive["name"],
            "version": inactive["version"],
            "destinations": [],
        }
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
            inactive["id"]: expected_inactive,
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
        assert remaining.status_code == 200 and remaining.json() == [expected_inactive]


@pytest.mark.postgres
async def test_running_service_loads_installed_adapter_and_dispatches(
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
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET)),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        payload = _platform("Новая площадка", "registry")
        for entry in payload["destinations"]:
            entry["enabled"] = entry["language"] == "ru"
        platform = await _register(client, payload)
        destination = next(item for item in platform["destinations"] if item["language"] == "ru")
        async with database_sessions.begin() as session:
            route = await propose_control_route(
                session,
                UUID(destination["id"]),
                adapter_key="registry-fixture.v1",
                credential_ref="fixture:registry-account",
                now=utc_now(),
            )
        path = f"/api/v1/channels/control-routes/{route.id}"
        data = {
            "expected_route_token": route.route_token,
            "title": "Проверка",
            "text": "Проверка адаптера",
            "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
        }
        assert (
            await client.post(f"{path}/approvals", headers=csrf(client), json=data)
        ).status_code == 409

        package = packages / "registry_fixture"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "integration.py").write_text(_PACKAGE, encoding="utf-8")
        config = settings / "AELEV_MEDIA_HOT_ADAPTER_TEST.json"
        config.write_text('["https://registry.test/ru"]', encoding="utf-8")
        await _tick(client)
        event = (database_sessions, "registry-fixture.v1", "fixture-01", "ready", b"{}", utc_now())
        assert await _store_event(*event)
        assert not await _store_event(*event)
        invalid = await client.post(
            f"{path}/approvals",
            headers=csrf(client),
            json={**data, "text": "x" * 51},
        )
        assert invalid.status_code == 422
        # Ошибка новой конфигурации не отключает действующую версию.
        config.write_text("{", encoding="utf-8")
        await _tick(client)
        approved = await client.post(f"{path}/approvals", headers=csrf(client), json=data)
        assert approved.status_code == 200, approved.text
        await _tick(client)
        config.write_text('["https://registry.test/ru"]', encoding="utf-8")
        async with database_sessions.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.kind == CONTROL_DELIVERY_KIND, Job.state == JobState.QUEUED)
                .values(available_at=utc_now() - timedelta(seconds=1))
            )
        await _tick(client)
        assert (await client.get(path)).json()["qualified_at"] is not None

        draft_id = await _new_draft(client, "Проверяем обычный выпуск.")
        await _approve_texts(client, database_sessions, draft_id)
        approvals = f"/api/v1/approvals/{draft_id}"
        preview = await client.put(
            f"{approvals}/destinations",
            headers=csrf(client),
            json={
                "expected_version": 0,
                "platform_names": [platform["name"]],
                "automatic_routes": {destination["id"]: str(route.id)},
            },
        )
        assert preview.status_code == 200, preview.text
        approval = await client.post(
            approvals,
            headers=csrf(client),
            json={"expected_preview_token": preview.json()["preview_token"]},
        )
        assert approval.status_code == 200, approval.text
        distribution = f"/api/v1/distribution/{draft_id}"
        schedule = await client.put(
            f"{distribution}/schedule",
            headers=csrf(client),
            json={
                "approval_id": approval.json()["id"],
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert schedule.status_code == 200, schedule.text
        await _tick(client)
        [sent] = (await client.get(f"{distribution}/automatic")).json()
        assert sent["attempt_state"] == "accepted" and sent["route_id"] == str(route.id)
