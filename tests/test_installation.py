import asyncio
import hashlib
import hmac
import json
import os
import sys
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpcore
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from aelev_media_engine import setup_delivery, setup_model_catalog, setup_web
from aelev_media_engine.ai.compatible import ChatCompletions
from aelev_media_engine.ai.responses import OpenAIResponses
from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.image_storage import ImageStorageUnavailable, S3ImageStorage
from aelev_media_engine.editorial_bot import menu
from aelev_media_engine.job_handlers import PROBE_KIND
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.security.account_email import InvitationMailer
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.security.models import Actor
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER
from aelev_media_engine.setup_config import (
    DatabaseInput,
    DeploymentInput,
    InstalledConfiguration,
    ModelConnection,
    ModelInput,
    SetupStore,
    WorkerInput,
)
from aelev_media_engine.setup_db import resolve_database
from aelev_media_engine.setup_state import INSTALLATION_KEY
from aelev_media_engine.site import create_site

_PASSWORD = "Installation_test_2026!"
_MODEL_KEY = "unit-test-only"
_S3 = {
    "endpoint": "https://storage.example.org",
    "region": "local",
    "bucket": "test-private",
    "access_key": "fixture-s3-access",
    "secret_key": "fixture-s3-secret",
}


@pytest.fixture
def storage_probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    completed: list[str] = []

    async def check_bucket(_self: S3ImageStorage) -> None:
        pass

    objects: dict[str, bytes] = {}

    async def put(_self: S3ImageStorage, key: str, content: bytes, media_type: str) -> None:
        assert key.startswith("installation-check/") and media_type == "text/plain"
        objects[key] = content

    async def get(_self: S3ImageStorage, key: str, size: int) -> bytes:
        assert len(objects[key]) == size
        return objects[key]

    async def delete(_self: S3ImageStorage, key: str) -> None:
        assert objects.pop(key)
        completed.append(key)

    monkeypatch.setattr(S3ImageStorage, "check_bucket", check_bucket)
    monkeypatch.setattr(S3ImageStorage, "put", put)
    monkeypatch.setattr(S3ImageStorage, "get", get)
    monkeypatch.setattr(S3ImageStorage, "delete", delete)
    return completed


async def test_installer_checks_configuration_on_the_current_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_SETUP_DIR", str(tmp_path / "setup"))
    monkeypatch.delenv("AELEV_MEDIA_DATABASE_URL", raising=False)
    monkeypatch.delenv(INSTALLATION_KEY, raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    store = SetupStore(tmp_path / "setup")
    headers = {"X-Setup-Code": urlsplit(store.browser_path()).fragment}
    health = 503

    async def deployment_health(_scope: Any, url: str, **_kwargs: Any) -> ExternalResponse:
        assert url == "https://app.example.org/healthz"
        return ExternalResponse(
            health, "application/json", {}, b'{"status":"awaiting_configuration"}', url
        )

    monkeypatch.setattr(setup_delivery, "request_external", deployment_health)
    app = create_site()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        image = f"ghcr.io/sapogov1978/aelev-media-engine:{version('aelev-media-engine')}"
        root = Path(__file__).resolve().parents[1]
        assert f'value="{image}" readonly' in (root / "install.html").read_text()
        assert f"    image: {image}" in (root / "compose.install.yaml").read_text().splitlines()
        page = await client.get("/setup")
        assert page.status_code == 200 and f"<code>{image}</code>" in page.text
        deployment = {"kind": "render", "public_url": "https://app.example.org"}
        worker = {"mode": "external", "provider": "scheduler"}
        components: dict[str, object] = {
            "deployment": deployment,
            "database": {"kind": "neon"},
            "components": {},
        }
        steps = {
            "deployment": deployment,
            "worker": {"deployment": deployment, "worker": worker},
            "components": components,
        }
        for step, payload in steps.items():
            assert (await client.post(f"/setup/check/{step}", json=payload)).status_code == 403
        invalid = await client.post(
            "/setup/check/deployment",
            json={"kind": "render", "public_url": "https://localhost"},
            headers=headers,
        )
        assert invalid.status_code == 422
        unreachable = await client.post("/setup/check/deployment", json=deployment, headers=headers)
        assert unreachable.status_code == 422 and "первого запуска" in unreachable.json()["detail"]
        health = 200
        assert (
            await client.post("/setup/check/deployment", json=deployment, headers=headers)
        ).is_success
        payload = steps["worker"]
        invalid = await client.post("/setup/check/worker", json=payload, headers=headers)
        assert invalid.status_code == 422 and "ссылку" in invalid.json()["detail"]
        worker["settings_url"] = "https://scheduler.example.org/settings"
        assert (await client.post("/setup/check/worker", json=payload, headers=headers)).is_success
        settings = {
            "AELEV_MEDIA_SMTP_HOST": "smtp.example.org",
            "AELEV_MEDIA_EMAIL_FROM": "editor@example.org",
        }
        components["components"] = settings

        async def unavailable(_mailer: InvitationMailer) -> None:
            raise OSError("secret error")

        async def connected(mailer: InvitationMailer) -> None:
            assert mailer.host == "smtp.example.org" and mailer.origin == deployment["public_url"]

        monkeypatch.setattr(InvitationMailer, "check_connection", unavailable)
        invalid = await client.post("/setup/check/components", json=components, headers=headers)
        assert invalid.status_code == 422 and "secret error" not in invalid.text
        monkeypatch.setattr(InvitationMailer, "check_connection", connected)
        assert (
            await client.post("/setup/check/components", json=components, headers=headers)
        ).is_success
        assert not store.state.exists()


@pytest.mark.postgres
async def test_separate_worker_reloads_settings_after_its_first_batch(
    migrated_schema: Settings, tmp_path: Path
) -> None:
    store = SetupStore(tmp_path / "state")
    configuration = InstalledConfiguration(
        identity=uuid4(),
        database_kind="postgresql",
        database_url=migrated_schema.database_url,
        deployment=DeploymentInput(kind="self_hosted"),
        worker=WorkerInput(mode="process", interval=10),
        model=ModelInput(provider="disabled"),
    )
    with store.locked():
        store.save(configuration)
    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine).begin() as session:
            await enqueue(
                session, kind=PROBE_KIND, idempotency_key="process-probe", payload={}, now=utc_now()
            )
    finally:
        await engine.dispose()

    environment = dict(os.environ, AELEV_MEDIA_SETUP_DIR=str(store.directory))
    environment.pop(INSTALLATION_KEY, None)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "aelev_media_engine",
        "worker",
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), 30)
        assert line and json.loads(line)["succeeded"] >= 1
        changed = configuration.model_copy(
            update={"version": 2, "worker": WorkerInput(mode="local")}
        )
        assert await store.update(changed, configuration.version)
        _, errors = await asyncio.wait_for(process.communicate(), 25)
        assert process.returncode == 0, errors.decode()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_installer_resolves_neon_project_to_a_direct_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Pool:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "Pool":
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

        async def request(self, verb: str, url: str, **_kwargs: object) -> httpcore.Response:
            endpoint = urlsplit(url)
            assert verb == "GET" and endpoint.hostname == "console.neon.tech"
            assert endpoint.path == "/api/v2/projects/sample-project/connection_uri"
            assert parse_qs(endpoint.query) == {
                "pooled": ["false"],
                "branch_id": ["br-demo"],
                "database_name": ["editorial"],
                "role_name": ["operator"],
            }
            response = httpcore.Response(
                200,
                content=(
                    b'{"uri":"postgresql://operator:fixture@ep-demo-pooler.aws.neon.tech/'
                    b'editorial?sslmode=require"}'
                ),
            )
            await response.aread()
            return response

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", Pool)
    form = DatabaseInput.model_validate(
        {
            "kind": "neon",
            "database": "editorial",
            "username": "operator",
            "neon": {
                "api_key": "managed-fixture-key",
                "project_id": "sample-project",
                "branch_id": "br-demo",
            },
        }
    )
    address = await resolve_database(form)
    assert urlsplit(address.get_secret_value()).hostname == "ep-demo.aws.neon.tech"


async def test_model_catalog_reads_gemini_pages_and_public_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def catalog(url: str, headers: list[tuple[str, str]]) -> bytes:
        if url == "https://aistudio.google.com/docs/pricing.md":
            assert headers == [("Accept", "text/markdown")]
            return b"""## Gemini Pro {% id="gemini-pro" %}
{% tab title="Standard" %}
  * Paid Tier, per 1M tokens in USD
  ---
  * Input price
  * Free of charge
  * $2.00, prompts <= 200k tokens
    $4.00, prompts > 200k tokens
  ---
  * Output price (including thinking tokens)
  * Free of charge
  * $12.00, prompts <= 200k tokens
    $18.00, prompts > 200k tokens
{% /tab %}
"""
        assert ("x-goog-api-key", _MODEL_KEY) in headers
        base = "https://generativelanguage.googleapis.com/v1beta/models"
        if url == base:
            return b"""{"models":[
                {"name":"models/gemini-embedding","supportedGenerationMethods":["embedContent"]},
                {"name":"models/gemini-pro","supportedGenerationMethods":["generateContent"]}
            ],"nextPageToken":"next+page"}"""
        assert url == base + "?pageToken=next%2Bpage"
        return b"""{"models":[
            {"name":"models/gemini-custom","supportedGenerationMethods":["generateContent"]}
        ]}"""

    monkeypatch.setattr(setup_model_catalog, "_get", catalog)
    monkeypatch.setattr(setup_model_catalog, "_price_cache", {})
    models = await setup_model_catalog.available_models(
        ModelConnection.model_validate({"provider": "gemini", "api_key": _MODEL_KEY})
    )
    assert list(models) == ["gemini-custom", "gemini-pro"]
    assert models["gemini-custom"] is None
    assert (price := models["gemini-pro"]) is not None
    assert price.input_usd_per_million == Decimal(4)
    assert price.output_usd_per_million == Decimal(18)


@pytest.mark.postgres
async def test_installation_creates_owner_disables_setup_and_updates_settings(
    postgres_schema: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    storage_probes: list[str],
) -> None:
    directory = tmp_path / "state"
    monkeypatch.delenv("AELEV_MEDIA_DATABASE_URL", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", raising=False)
    monkeypatch.setenv("AELEV_MEDIA_SETUP_DIR", str(directory))
    calls: list[str] = []
    origin = "https://install.test"
    token = "123456789:bot-token-fixture-0123456789"

    async def reachable(public_origin: str, *_args: Any) -> None:
        assert public_origin == origin

    async def bot(credentials: Any, public_origin: str) -> str:
        assert credentials.get_secret_value() == token and public_origin == origin
        return "FixtureEditorialBot"

    monkeypatch.setattr(setup_web, "confirm_web_address", reachable)
    monkeypatch.setattr(setup_web, "confirm_deployment", reachable)
    monkeypatch.setattr(setup_web, "prepare_bot", bot)

    async def catalog(url: str, headers: list[tuple[str, str]]) -> bytes:
        if url == "https://developers.openai.com/api/docs/pricing.md":
            assert headers == [("Accept", "text/markdown")]
            return (
                b"### Standard pricing data\n"
                b"| Model | Input | Output | Cached input |\n"
                b"| gpt-4.1-mini | $0.40 | $1.60 | $0.10 |\n"
                b"| gpt-6-luna | $0.10 | $0.50 | $0.01 |\n"
                b"### Batch pricing data\n"
                b"| gpt-4.1-mini | $0.20 | $0.80 | $0.05 |\n"
            )
        if url == "https://api.openai.com/v1/models":
            assert ("Authorization", f"Bearer {_MODEL_KEY}") in headers
            return b"""{"data":[
                {"id":"gpt-4.1-mini"},{"id":"gpt-6-luna"},{"id":"gpt-6-unpriced"},
                {"id":"text-embedding-3"}
            ]}"""
        assert url == "http://ollama:11434/v1/models"
        assert headers == [("Accept", "application/json")]
        return b'{"data":[{"id":"qwen3:8b"}]}'

    monkeypatch.setattr(setup_model_catalog, "_get", catalog)
    monkeypatch.setattr(setup_model_catalog, "_price_cache", {})

    async def respond(_self: OpenAIResponses, *, model: str, **_kwargs: Any) -> SimpleNamespace:
        calls.append(model)
        return SimpleNamespace(data={"connected": True})

    monkeypatch.setattr(OpenAIResponses, "request_structured", respond)
    chat_requests = []

    async def chat_response(
        client: ChatCompletions, content: bytes, *, wait_for_result: bool
    ) -> bytes:
        assert not wait_for_result
        assert client._endpoint == "http://ollama:11434/v1/chat/completions"
        assert client._key is None
        chat_requests.append(json.loads(content))
        return (
            b'{"choices":[{"finish_reason":"stop","message":{"content":"{\\"connected\\":true}"}}],'
            b'"usage":{"prompt_tokens":20,"completion_tokens":4}}'
        )

    monkeypatch.setattr(ChatCompletions, "_post", chat_response)

    app = create_site()
    setup = {
        "database": {
            "kind": "postgresql",
            "url": postgres_schema.database_url.get_secret_value(),
        },
        "deployment": {"kind": "self_hosted", "public_url": origin},
        "worker": {"mode": "local", "interval": 10},
        "model": {"provider": "openai", "model": "gpt-4.1-mini", "api_key": _MODEL_KEY},
        "storage_provider": "s3",
        "components": {setup_delivery.BOT_TOKEN: token},
        "storage": _S3,
        "login": "administrator",
        "password": _PASSWORD,
    }
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=origin) as client,
    ):
        assert (await client.get("/")).headers["location"] == "/setup"
        assert (await client.get("/setup")).status_code == 200
        assert (await client.get("/readyz")).status_code == 503
        assert (await client.post("/setup/complete", json=setup)).status_code == 403
        launch = urlsplit(SetupStore(directory).browser_path())
        assert launch.path == "/setup"
        code = launch.fragment
        page = (await client.get("/setup")).text
        assert code not in page and 'name="setup_code"' not in page
        assert 'name="AELEV_MEDIA_SMTP_HOST"' in page
        assert "data-skip-mail formnovalidate" in page
        assert 'name="smtp_panel"' not in page and 'name="mail_public_url"' not in page
        assert "AELEV_MEDIA_BACKUP_" not in page
        assert 'name="AELEV_MEDIA_GITHUB_WEBHOOK_SECRET"' not in page
        runtime_limits = {
            "AELEV_MEDIA_WEBHOOK_MAX_BYTES": "65536",
            "AELEV_MEDIA_TICK_MAX_JOBS": "15",
            "AELEV_MEDIA_TICK_MAX_SECONDS": "25",
        }
        assert all(f'name="{name}"' not in page for name in runtime_limits)
        assert 'name="bot_setup" value="skip"' not in page
        assert 'name="storage_provider" type="radio" value="skip"' not in page
        assert 'name="AELEV_MEDIA_EDITORIAL_BOT_TOKEN"' in page
        headers = {"X-Setup-Code": code}
        for incomplete_setup in (
            {k: v for k, v in setup.items() if k != "storage"},
            {**setup, "storage": None},
        ):
            missing = await client.post("/setup/complete", json=incomplete_setup, headers=headers)
            assert missing.status_code == 422

        async def denied(_self: S3ImageStorage, key: str, size: int) -> bytes:
            raise ImageStorageUnavailable("AccessDenied")

        with monkeypatch.context() as denied_access:
            denied_access.setattr(S3ImageStorage, "get", denied)
            for path, body in (("/setup/check/storage", _S3), ("/setup/complete", setup)):
                response = await client.post(path, json=body, headers=headers)
                assert response.status_code == 422 and "S3" in response.json()["detail"]
        assert not directory.joinpath("installation.enc").exists()
        disabled_backup = {setup_delivery.BOT_TOKEN: token, "AELEV_MEDIA_BACKUP_ENABLED": "false"}
        rejected = await client.post(
            "/setup/complete", json={**setup, "components": disabled_backup}, headers=headers
        )
        assert rejected.status_code == 422
        missing_bot = await client.post(
            "/setup/complete", json={**setup, "components": {}}, headers=headers
        )
        assert missing_bot.status_code == 422 and "токен бота" in missing_bot.json()["detail"]
        local_address = await client.post(
            "/setup/complete",
            json={**setup, "deployment": {"kind": "self_hosted", "public_url": "http://localhost"}},
            headers=headers,
        )
        assert (
            local_address.status_code == 422 and "публичный HTTPS" in local_address.json()["detail"]
        )
        assert not directory.joinpath("installation.enc").exists()
        assert (await client.post("/setup/check/access")).status_code == 403
        assert (await client.post("/setup/check/access", headers=headers)).status_code == 200
        database = await client.post(
            "/setup/check/database", json=setup["database"], headers=headers
        )
        assert database.status_code == 200, database.text
        connection = {"provider": "openai", "api_key": _MODEL_KEY}
        assert (await client.post("/setup/models", json=connection)).status_code == 403
        models = await client.post("/setup/models", json=connection, headers=headers)
        assert models.json() == {
            "models": [
                {"id": "gpt-4.1-mini", "priced": True},
                {
                    "id": "gpt-6-luna",
                    "priced": True,
                    "efforts": ["none", "low", "medium", "high", "xhigh", "max"],
                },
                {"id": "gpt-6-unpriced", "priced": False},
            ]
        }
        assert _MODEL_KEY not in models.text
        for path in ("/setup/check/model", "/setup/complete"):
            invalid_model = {**connection, "model": "gpt-11-supermax"}
            payload = (
                invalid_model if path.endswith("/model") else {**setup, "model": invalid_model}
            )
            invalid = await client.post(path, json=payload, headers=headers)
            assert invalid.status_code == 422 and "недоступна" in invalid.json()["detail"]
        assert not calls
        unpriced = await client.post(
            "/setup/check/model",
            json={**connection, "model": "gpt-6-unpriced"},
            headers=headers,
        )
        assert unpriced.status_code == 200, unpriced.text
        probe = await client.post("/setup/check/model", json=setup["model"], headers=headers)
        assert probe.status_code == 200, probe.text
        previous_probes = len(storage_probes)
        s3 = await client.post("/setup/check/storage", json=setup["storage"], headers=headers)
        assert s3.status_code == 200, s3.text
        assert len(storage_probes) == previous_probes + 1
        done = await client.post("/setup/complete", json=setup, headers=headers)
        assert done.status_code == 200, done.text
        assert calls == ["gpt-6-unpriced", "gpt-4.1-mini", "gpt-4.1-mini"]
        assert len(set(storage_probes)) == previous_probes + 2
        assert urlsplit(SetupStore(directory).browser_path()).path == "/setup/finish"
        assert (await client.get("/readyz")).status_code == 200
        assert (await client.post("/setup/finish/complete", headers=headers)).status_code == 422
        async with asyncio.timeout(12):
            while True:
                progress = await client.post("/setup/finish/status", headers=headers)
                assert progress.status_code == 200 and progress.json()["app_ready"]
                if progress.json()["worker_ready"]:
                    break
                await asyncio.sleep(0.1)
        assert not progress.json()["bot_ready"]
        assert (await client.post("/setup/finish/complete", headers=headers)).status_code == 422
        engine = create_engine(postgres_schema)
        try:
            async with create_sessions(engine).begin() as session:
                await session.execute(
                    update(Actor)
                    .where(Actor.login == setup["login"])
                    .values(telegram_user_id=12345678)
                )
        finally:
            await engine.dispose()
        finished = await client.post("/setup/finish/complete", headers=headers)
        assert finished.json() == {"url": origin + "/manage/login"}
        assert not (directory / "setup-code").exists()
        assert SetupStore(directory).browser_path() == "/manage/login"
        assert _MODEL_KEY not in (directory / "installation.enc").read_text()
        assert (await client.get("/setup")).status_code == 404
        assert (
            await client.post("/setup/complete", json=setup, headers=headers)
        ).status_code == 404
        assert (await client.get("/readyz")).status_code == 200
        assert (await client.get("/api/v1/settings/installation")).status_code == 401
        login = await client.post(
            "/api/v1/auth/login", json={"login": setup["login"], "password": _PASSWORD}
        )
        assert login.status_code == 200, login.text
        settings = "/api/v1/settings/installation"
        before = await client.get(settings)
        profile = before.json()
        assert profile["editable"] and profile["model"]["key_saved"]
        assert Decimal(profile["model"]["input_price"]) == Decimal("0.40")
        assert Decimal(profile["model"]["output_price"]) == Decimal("1.60")
        assert _MODEL_KEY not in before.text
        assert profile["storage"]["bucket"] == "test-private"
        assert profile["storage_provider"] == "s3"
        assert "fixture-s3-secret" not in before.text
        store = SetupStore(directory)
        installed = store.load()
        assert installed is not None
        runtime = store.credential_environment() | installed.runtime_values()
        assert runtime["AELEV_MEDIA_IMAGE_S3_BUCKET"] == "test-private"
        assert (
            runtime["AELEV_MEDIA_DATABASE_URL"] == postgres_schema.database_url.get_secret_value()
        )
        assert not runtime.get("AELEV_MEDIA_BACKUP_S3_BUCKET")
        assert runtime["AELEV_MEDIA_BACKUP_KEY_B64"] not in before.text
        settings_page = (await client.get("/manage/settings")).text
        assert "installation-form" in settings_page
        for role in ("editor", "writer"):
            for option in ("model", "effort"):
                assert f'name="{role}_{option}"' in settings_page
        assert "data-skip-mail" not in settings_page
        assert "AELEV_MEDIA_BACKUP_" not in settings_page
        assert "<summary>Приём вебхуков</summary>" in settings_page
        assert all(f'name="{name}"' not in settings_page for name in runtime_limits)
        components = {
            "AELEV_MEDIA_GITHUB_WEBHOOK_SECRET": "g" * 48,
            "AELEV_MEDIA_SMTP_HOST": "smtp.example.org",
            "AELEV_MEDIA_EMAIL_FROM": "news@example.org",
        }
        roles = {
            "editor_model": "gpt-6-luna",
            "editor_effort": "high",
            "writer_model": "gpt-6-luna",
            "writer_effort": "medium",
            "reviewer_model": "gpt-6-luna",
            "reviewer_effort": "low",
        }
        change = {
            "version": profile["version"],
            "deployment": {"kind": "self_hosted", "public_url": "https://news.example.org"},
            "worker": {"mode": "external", "tick_secret": "x" * 48},
            "model": {
                "provider": "openai",
                "model": "gpt-6-luna",
                "monthly_budget_usd": "2",
                "development": roles,
            },
            "components": components | runtime_limits,
        }
        assert (await client.put(settings, json=change)).status_code == 403
        csrf = {CSRF_HEADER: client.cookies[CSRF_COOKIE]}
        rejected = await client.put(
            settings,
            json={**change, "components": {"AELEV_MEDIA_BACKUP_ENABLED": "false"}},
            headers=csrf,
        )
        assert rejected.status_code == 422
        removal = await client.put(settings, json={**change, "storage": None}, headers=csrf)
        assert removal.status_code == 422
        assert (await client.get(settings)).json()["storage"] == profile["storage"]
        models = await client.post(f"{settings}/models", json={"provider": "openai"}, headers=csrf)
        assert models.status_code == 200 and len(models.json()["models"]) == 3

        async def reachable_new(public_origin: str) -> None:
            assert public_origin == "https://news.example.org"

        async def checked_bot(credentials: Any, public_origin: str, previous_origin: str) -> str:
            assert credentials.get_secret_value() == token
            assert previous_origin == origin and public_origin == "https://news.example.org"
            return "FixtureEditorialBot"

        registered = []

        async def registered_bot(credentials: Any, secret: Any, public_origin: str) -> None:
            assert credentials.get_secret_value() == token and secret.get_secret_value()
            registered.append(public_origin)

        async def smtp_connection(mailer: InvitationMailer) -> None:
            assert mailer.host == "smtp.example.org"

        monkeypatch.setattr(setup_web, "confirm_web_address", reachable_new)
        monkeypatch.setattr(setup_web, "prepare_bot", checked_bot)
        monkeypatch.setattr(setup_web, "register_editorial_bot", registered_bot)
        monkeypatch.setattr(InvitationMailer, "check_connection", smtp_connection)
        for bad_role in (
            {"editor_model": "unlisted", "editor_effort": None},
            {"writer_model": "gpt-6.2-sol", "writer_effort": "none"},
        ):
            invalid_roles = {
                **change,
                "model": {**change["model"], "development": {**roles, **bad_role}},
            }
            rejected = await client.put(settings, json=invalid_roles, headers=csrf)
            assert rejected.status_code == 422
        saved = await client.put(settings, json=change, headers=csrf)
        assert registered == ["https://news.example.org"]
        assert saved.status_code == 200, saved.text
        assert "x" * 48 not in saved.text
        assert runtime_limits.keys().isdisjoint(saved.json()["components"])
        assert calls[-1] == "gpt-6-luna"
        assert (await client.put(settings, json=change, headers=csrf)).status_code == 409
        profile = (await client.get(settings)).json()
        assert profile["version"] == 2 and profile["worker"]["mode"] == "external"
        assert profile["model"]["development"] == roles
        updated = store.load()
        assert updated is not None
        assert setup_web.installation_ai_settings(updated).development.model_dump() == roles
        assert profile["components"]["AELEV_MEDIA_GITHUB_WEBHOOK_SECRET"] == {"saved": True}
        assert runtime_limits.keys().isdisjoint(profile["components"])
        assert profile["components"]["AELEV_MEDIA_SMTP_HOST"] == {"value": "smtp.example.org"}
        webhook = await client.post(
            "/webhooks/github",
            content=b"{}",
            headers={
                "X-Hub-Signature-256": "sha256=" + hmac.digest(b"g" * 48, b"{}", "sha256").hex(),
                "X-GitHub-Delivery": str(uuid4()),
                "X-GitHub-Event": "ping",
            },
        )
        assert webhook.status_code == 202, webhook.text
        ollama = await client.put(
            settings,
            headers=csrf,
            json={
                **change,
                "version": 2,
                "model": {"provider": "ollama", "model": "qwen3:8b"},
                "components": components,
            },
        )
        assert ollama.status_code == 200, ollama.text
        assert chat_requests[0]["model"] == "qwen3:8b"
        assert not ollama.json()["model"]["key_saved"]
        assert Decimal(ollama.json()["model"]["input_price"]) == 0
        configuration = SetupStore(directory).load()
        assert configuration is not None
        environment = configuration.runtime_values()
        assert {name: environment[name] for name in runtime_limits} == runtime_limits
        assert (await client.get("/readyz")).status_code == 200

    restarted = create_site()
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url="https://install.test"
        ) as client,
    ):
        assert (await client.get("/")).headers["location"] == "/manage"
        assert (await client.get("/readyz")).status_code == 200


@pytest.mark.postgres
@pytest.mark.parametrize("from_file", [False, True], ids=["local-state", "browser-file"])
async def test_local_milestones_launch_stateless_render_and_activate_telegram(
    postgres_schema: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    from_file: bool,
    storage_probes: list[str],
) -> None:
    local_state = tmp_path / "installer"
    monkeypatch.setenv("AELEV_MEDIA_SETUP_DIR", str(local_state))
    for name in ("AELEV_MEDIA_DATABASE_URL", INSTALLATION_KEY, "RENDER"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", "AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY"):
        monkeypatch.delenv(name, raising=False)
    if from_file:
        monkeypatch.setenv(INSTALLATION_KEY, Fernet.generate_key().decode())
        monkeypatch.setenv("RENDER", "true")
    token = "123456789:bot-token-fixture-0123456789"
    telegram_url = ""
    telegram_secret = ""
    commands: list[dict[str, str]] = []

    async def telegram_call(
        secret: Any, *, path: str, content: bytes, **_kwargs: Any
    ) -> ExternalResponse:
        nonlocal telegram_url, telegram_secret, commands
        assert secret.get_secret_value() == token
        payload = json.loads(content)
        match path:
            case "/getMe":
                result: object = {"is_bot": True, "username": "FixtureEditorialBot"}
            case "/getWebhookInfo":
                result = {"url": telegram_url}
            case "/setWebhook":
                telegram_url, telegram_secret = payload["url"], payload["secret_token"]
                assert payload["allowed_updates"] == ["message", "callback_query"]
                result = True
            case "/setMyCommands":
                commands = payload["commands"]
                result = True
            case "/getMyCommands":
                result = commands
            case _:
                raise AssertionError(path)
        return ExternalResponse(
            200, "application/json", {}, json.dumps({"ok": True, "result": result}).encode(), ""
        )

    monkeypatch.setattr(setup_delivery, "_exchange", telegram_call)
    monkeypatch.setattr(menu, "_exchange", telegram_call)
    origin = "https://render-fixture.example.org"
    scheduler_url = "https://scheduler-fixture.example.org/settings"

    async def check_public_address(public_origin: str) -> None:
        assert public_origin == origin

    monkeypatch.setattr(setup_web, "confirm_web_address", check_public_address)
    deployment = {"kind": "render", "public_url": origin}
    wizard = create_site()
    async with (
        wizard.router.lifespan_context(wizard),
        AsyncClient(
            transport=ASGITransport(app=wizard), base_url="http://localhost:8080"
        ) as browser,
    ):
        code = {"X-Setup-Code": (local_state / "setup-code").read_text()}
        setup_page = await browser.get("/setup")
        assert "/newbot" in setup_page.text
        file_headers = {**code, "Origin": "null"}
        if from_file:
            assert "frame-ancestors file:" in setup_page.headers["content-security-policy"]
            preflight = await browser.options("/setup/browser", headers={"Origin": "null"})
            assert preflight.status_code == 204
            assert preflight.headers["access-control-allow-origin"] == "null"
            unauthorized = await browser.post("/setup/browser", headers={"Origin": "null"})
            assert unauthorized.status_code == 403
            ordinary_page = await browser.post(
                "/setup/browser", headers={**code, "Origin": "https://other.example"}
            )
            assert ordinary_page.status_code == 403
            active = await browser.post("/setup/browser", headers=file_headers)
            assert active.json() == {"path": "/setup"}
            assert (
                "access-control-allow-origin"
                not in (await browser.post("/setup/check/access", headers=file_headers)).headers
            )
        bot_payload = {"token": token, "deployment": deployment}
        telegram_url = "https://another-installation.example.org/webhook"
        occupied = await browser.post("/setup/check/bot", json=bot_payload, headers=code)
        assert (
            occupied.status_code == 422
            and "подключён к другому адресу" in occupied.json()["detail"]
        )
        assert telegram_url == "https://another-installation.example.org/webhook"
        telegram_url = ""
        bot = await browser.post("/setup/check/bot", json=bot_payload, headers=code)
        assert bot.json() == {"username": "FixtureEditorialBot"}
        completed = await browser.post(
            "/setup/complete",
            headers=code,
            json={
                "database": {
                    "kind": "postgresql",
                    "url": postgres_schema.database_url.get_secret_value(),
                },
                "deployment": deployment,
                "storage": _S3,
                "model": {"provider": "disabled"},
                "worker": {
                    "mode": "external",
                    "provider": "scheduler",
                    "settings_url": scheduler_url,
                },
                "components": {setup_delivery.BOT_TOKEN: token},
                "login": "cloud-owner",
                "password": _PASSWORD,
            },
        )
        assert completed.json() == {"ok": True, "verify": True}, completed.text
        assert len(storage_probes) == 1
        assert (await browser.get("/")).headers["location"] == "/setup/finish"
        resumed = urlsplit(SetupStore(local_state).browser_path())
        assert resumed.path == "/setup/finish" and resumed.fragment == code["X-Setup-Code"]
        assert (await browser.post("/setup/finish/access")).status_code == 403
        assert (await browser.post("/setup/finish/access", headers=code)).status_code == 200
        assert (await browser.post("/setup/finish/parameters")).status_code == 403
        parameters = (await browser.post("/setup/finish/parameters", headers=code)).json()
        expected_parameters = {"AELEV_MEDIA_DATABASE_URL"}
        if not from_file:
            expected_parameters.add(INSTALLATION_KEY)
        assert set(parameters["render"]) == expected_parameters
        tick_secret = parameters["worker"]["AELEV_MEDIA_TICK_SECRET"]
        assert len(tick_secret) == 43
        finish_page = (await browser.get("/setup/finish")).text
        assert f'href="{scheduler_url}"' in finish_page and "node worker.mjs" in finish_page
        render_copy = (
            "Скопировать подключение к базе" if from_file else "Скопировать две строки для Render"
        )
        assert render_copy in finish_page
        assert "Import from .env" in finish_page and "Add variables" in finish_page
        assert all(value not in finish_page for value in parameters["render"].values())
        assert "install.html" in finish_page
        assert "журнал" not in finish_page and 'id="check-installation"' not in finish_page
        assert tick_secret not in finish_page
        assert token not in json.dumps(parameters)

        monkeypatch.setenv("AELEV_MEDIA_SETUP_DIR", str(tmp_path / "empty-render-filesystem"))
        monkeypatch.setenv("RENDER", "true")
        async with AsyncClient(
            transport=ASGITransport(app=create_site()), base_url=origin
        ) as waiting:
            assert (await waiting.get("/readyz")).status_code == 503
            assert (await waiting.get("/setup")).status_code == (200 if from_file else 404)
        for name, value in parameters["render"].items():
            monkeypatch.setenv(name, value)
        hosted = create_site()
        async with (
            hosted.router.lifespan_context(hosted),
            AsyncClient(transport=ASGITransport(app=hosted), base_url=origin) as cloud,
        ):
            assert (await cloud.get("/setup")).status_code == 404
            assert (await cloud.get("/readyz")).status_code == 200
            assert (
                await cloud.get("/internal/installation-proof", params={"nonce": "a" * 32})
            ).status_code == 404

            async def deployed(_scope: Any, url: str, **kwargs: Any) -> ExternalResponse:
                response = await cloud.get(url, headers=kwargs["headers"])
                return ExternalResponse(
                    response.status_code, "application/json", {}, response.content, url
                )

            monkeypatch.setattr(setup_delivery, "request_external", deployed)
            control = cloud if from_file else browser
            if from_file:
                resumed_file = await control.post("/setup/browser", headers=file_headers)
                assert resumed_file.json() == {"path": "/setup/finish"}
                assert render_copy not in (await control.get("/setup/finish")).text
            progress = await control.post("/setup/finish/status", headers=code)
            assert progress.json() == {"app_ready": True, "worker_ready": False, "bot_ready": False}
            assert (await control.post("/setup/finish/complete", headers=code)).status_code == 422
            tick_id = str(uuid4())
            timestamp = str(int(utc_now().timestamp()))
            message = f"v1\n{timestamp}\n{tick_id}\n{hashlib.sha256(b'').hexdigest()}".encode()
            tick = await cloud.post(
                "/internal/tick",
                headers={
                    "X-AELEV-Tick-ID": tick_id,
                    "X-AELEV-Tick-Timestamp": timestamp,
                    "X-AELEV-Tick-Signature": "sha256="
                    + hmac.digest(tick_secret.encode(), message, "sha256").hex(),
                },
            )
            assert tick.status_code == 200 and tick.json()["succeeded"] >= 1, tick.text
            assert (await control.post("/setup/finish/complete", headers=code)).status_code == 422
            invitation = await control.post("/setup/finish/bot", headers=code)
            assert invitation.status_code == 200, invitation.text
            assert telegram_url == origin + "/webhooks/telegram-editorial"
            assert commands
            start = parse_qs(urlsplit(invitation.json()["invitation"]).query)["start"][0]
            linked = await cloud.post(
                "/webhooks/telegram-editorial",
                headers={"X-Telegram-Bot-Api-Secret-Token": telegram_secret},
                json={
                    "update_id": 12345,
                    "message": {
                        "message_id": 1,
                        "chat": {"id": 12345678, "type": "private"},
                        "from": {"id": 12345678, "is_bot": False, "first_name": "Owner"},
                        "text": f"/start {start}",
                    },
                },
            )
            assert linked.status_code == 200 and "подключён" in linked.json()["text"], linked.text
            finished = await control.post("/setup/finish/complete", headers=code)
            assert finished.json() == {"url": origin + "/manage/login"}, finished.text
            assert (await control.post("/setup/finish/parameters", headers=code)).status_code == (
                404 if from_file else 403
            )
            if not from_file:
                assert SetupStore(local_state).browser_path() == "/setup/finish"

        restarted = create_site()
        async with (
            restarted.router.lifespan_context(restarted),
            AsyncClient(transport=ASGITransport(app=restarted), base_url=origin) as cloud,
        ):
            assert not (tmp_path / "empty-render-filesystem" / "installation.enc").exists()
            if from_file:
                assert (await cloud.post("/setup/browser", headers=file_headers)).status_code == 404
            login = await cloud.post(
                "/api/v1/auth/login", json={"login": "cloud-owner", "password": _PASSWORD}
            )
            assert login.status_code == 200, login.text
            profile = await cloud.get("/api/v1/auth/profile")
            assert profile.json()["telegram_user_id"] == "12345678"
            auth = {CSRF_HEADER: cloud.cookies[CSRF_COOKIE]}
            endpoint = "/api/v1/settings/installation"
            version = (await cloud.get(endpoint)).json()["version"]
            assert version == (2 if from_file else 1)
            change = {
                "version": version,
                "deployment": {"kind": "render", "public_url": origin},
                "model": {"provider": "disabled", "monthly_budget_usd": "2"},
                "worker": {"mode": "external", "provider": "cloudflare"},
            }
            edited = await cloud.put(endpoint, json=change, headers=auth)
            assert edited.status_code == 200 and edited.json()["version"] == version + 1, (
                edited.text
            )
            assert token not in edited.text and tick_secret not in edited.text
            assert (await cloud.put(endpoint, json=change, headers=auth)).status_code == 409

        restored = create_site()
        async with (
            restored.router.lifespan_context(restored),
            AsyncClient(transport=ASGITransport(app=restored), base_url=origin) as cloud,
        ):
            await cloud.post(
                "/api/v1/auth/login", json={"login": "cloud-owner", "password": _PASSWORD}
            )
            assert (await cloud.get(endpoint)).json()["version"] == version + 1


@pytest.mark.postgres
async def test_environment_installation_can_be_reconfigured_after_restart(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sqlalchemy import select
    from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

    from aelev_media_engine.setup_db import InstallationBinding
    from aelev_media_engine.setup_state import database_store_from_environment

    monkeypatch.delenv(INSTALLATION_KEY, raising=False)
    monkeypatch.setenv("AELEV_MEDIA_SETUP_DIR", str(tmp_path / "empty"))
    monkeypatch.setenv("AELEV_MEDIA_DATABASE_URL", migrated_schema.database_url.get_secret_value())
    monkeypatch.setenv("AELEV_MEDIA_BOOTSTRAP_TOKEN", _BOOTSTRAP_TOKEN)
    monkeypatch.setenv("AELEV_MEDIA_BACKUP_KEY_B64", Fernet.generate_key().decode())
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_API_KEY", _MODEL_KEY)
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_FACT_CHECK_MODEL", "fixture-fact-model")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_EDITOR_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://news.example.org")
    monkeypatch.setenv("AELEV_MEDIA_TICK_SECRET", "fixture-tick-" * 4)
    endpoint = "/api/v1/settings/installation"
    app = create_site()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="https://news.example.org"
        ) as client,
    ):
        assert (await client.get("/setup")).status_code == 404
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        before = (await client.get(endpoint)).json()
        assert (
            before["editable"] and before["model"]["key_saved"] and before["worker"]["secret_saved"]
        )
        patch = {
            "version": before["version"],
            "deployment": before["deployment"],
            "worker": {"mode": "external", "interval": 55},
        }
        first = await client.put(endpoint, json=patch, headers=csrf(client))
        assert first.status_code == 200, first.text
        assert _MODEL_KEY not in first.text
        assert "fixture-tick-" not in first.text
        assert (await client.put(endpoint, json=patch, headers=csrf(client))).status_code == 409

    store = database_store_from_environment()
    assert store is not None
    try:
        record = await store.read()
        settings = setup_web.installation_ai_settings(record)
        assert settings.fact_check_model == "fixture-fact-model"
        assert settings.development_editor_model == "gpt-6.2-sol"
        assert settings.development_news_model == "gpt-6.2-sol"
        assert settings.development.effort(editor=True) == "xhigh"
        assert settings.development.effort(editor=False) == "xhigh"
        record.model.development = OpenAISettings(
            development_editor_model="gpt-6.3-astra",
            development_editor_effort="low",
            development_news_effort="medium",
        ).development
        changed = setup_web.installation_ai_settings(record)
        assert changed.development == record.model.development
        assert changed.fact_check_model == "fixture-fact-model"
        async with store.engine.connect() as connection:
            payload = await connection.scalar(select(InstallationBinding.configuration))
        assert payload and _MODEL_KEY.encode() not in payload
    finally:
        await store.close()
    monkeypatch.delenv("AELEV_MEDIA_OPENAI_API_KEY")
    app = create_site()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="https://news.example.org"
        ) as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        saved = (await client.get(endpoint)).json()
        assert saved["version"] == before["version"] + 1
        assert saved["worker"]["interval"] == 55 and saved["model"]["key_saved"]

    monkeypatch.delenv("AELEV_MEDIA_BACKUP_KEY_B64")
    app = create_site()
    with pytest.raises(RuntimeError, match="восстановите постоянный ключ"):
        async with app.router.lifespan_context(app):
            pytest.fail("Сервис запустился с устаревшими параметрами окружения.")
