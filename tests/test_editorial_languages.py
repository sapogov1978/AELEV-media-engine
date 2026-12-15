from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from conftest import finish_daily_backup, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_editorial_translation import (
    TranslationFixture,
    _approve_original,
    _process,
    _request_own_release,
)
from test_inbound import TICK_SECRET
from test_security_api import (
    _AUTHOR_PASSWORD,
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    create_owner,
    csrf,
    login,
)

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.inbound import InboundSettings

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_LANGUAGES = f"{_CONTENT}/languages"


class ControlledTranslator(TranslationFixture):
    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        return TranslationResult(
            target_language=request.target_language,
            title=request.title,
            text=f"Test translation for {request.target_language}.",
        )


@pytest.fixture
def configured_translator() -> ControlledTranslator:
    return ControlledTranslator()


@pytest.fixture
async def fresh_editorial_client(
    postgres_schema: Settings, configured_translator: ControlledTranslator
) -> AsyncIterator[AsyncClient]:
    run_cli(postgres_schema, "alembic", "upgrade", "head")
    run_cli(postgres_schema, "alembic", "check")
    await finish_daily_backup(postgres_schema)
    from test_editorial_images import ImageStorageFixture

    app = create_app(
        postgres_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        translation_provider=configured_translator,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def test_operator_configures_languages_and_editor_translates_a_new_post(
    fresh_editorial_client: AsyncClient, configured_translator: ControlledTranslator
) -> None:
    client = fresh_editorial_client
    initial = (await client.get(_LANGUAGES)).json()
    assert initial == {"version": 1, "primary_language": "ru", "languages": ["ru"]}
    content = {"title": "Editorial example", "text": "A test article.", "author_approved": True}
    key = {"Idempotency-Key": str(uuid4())}
    created = await client.post(_CONTENT, headers={**csrf(client), **key}, json=content)
    assert created.status_code == 201, created.text
    old = created.json()
    assert old["language"] == "ru" and old["release_languages"] == ["ru"]
    platform = await client.post(
        "/api/v1/channels",
        headers=csrf(client),
        json={
            "name": "Editor test",
            "destinations": [{"language": "ru", "url": "https://magazine.test/ru"}],
        },
    )
    assert platform.status_code == 201, platform.text
    platform_data = platform.json()
    account = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={
            "login": "operator",
            "password": _AUTHOR_PASSWORD,
            "roles": ["operator"],
        },
    )
    assert account.status_code == 201, account.text
    await login(client, "operator", _AUTHOR_PASSWORD)
    assert (await client.post(_CONTENT, headers=csrf(client), json=content)).status_code == 403
    languages = [
        "de-DE",
        "fr",
        "zh-Hant-TW",
        "pt-BR",
        "ru",
        "ar",
        "ja",
        "es",
        "nl",
        "sv",
        "sr-Cyrl",
    ]
    profile = {
        "expected_version": initial["version"],
        "primary_language": "DE-de",
        "languages": [*languages[1:3], "pt-br", *languages[4:], "de-DE"],
    }
    configured = await client.put(_LANGUAGES, headers=csrf(client), json=profile)
    assert configured.status_code == 200, configured.text
    assert configured.json()["languages"] == languages
    assert (await client.put(_LANGUAGES, headers=csrf(client), json=profile)).status_code == 409
    invalid = {**profile, "expected_version": 2, "languages": []}
    assert (await client.put(_LANGUAGES, headers=csrf(client), json=invalid)).status_code == 422

    await login(client, "owner", _OWNER_PASSWORD)
    repeated = await client.post(_CONTENT, headers={**csrf(client), **key}, json=content)
    assert repeated.status_code == 201 and repeated.json()["id"] == old["id"]
    [updated_platform] = (await client.get("/api/v1/channels")).json()
    original_destination = next(
        row for row in updated_platform["destinations"] if row["language"] == "ru"
    )
    assert original_destination == platform_data["destinations"][0]
    assert updated_platform["version"] == platform_data["version"]
    assert {row["language"] for row in updated_platform["destinations"]} == set(languages)
    assert all(
        not row["enabled"] for row in updated_platform["destinations"] if row["language"] != "ru"
    )
    assert (await client.get(f"{_CONTENT}/{old['id']}")).json()["release_languages"] == ["ru"]

    created = await client.post(_CONTENT, headers=csrf(client), json=content)
    assert created.status_code == 201, created.text
    draft = created.json()
    assert draft["language"] == "de-DE"
    assert draft["release_languages"] == configured.json()["languages"]
    assert await _process(client) == 0
    assert not configured_translator.requests
    path = f"{_CONTENT}/{draft['id']}"
    await _approve_original(client, path)
    assert await _process(client) == 0
    await _request_own_release(client, draft["id"])
    processed = 0
    while batch := await _process(client):
        processed += batch
        assert processed < len(languages)
    assert processed == len(languages) - 1
    assert {item.target_language for item in configured_translator.requests} == set(languages[1:])
    assert len((await client.get(path)).json()["revisions"]) == len(languages)

    configured = await client.put(
        _LANGUAGES,
        headers=csrf(client),
        json={
            "expected_version": 2,
            "primary_language": "de-DE",
            "languages": ["de-DE"],
        },
    )
    assert configured.status_code == 200, configured.text
    created = await client.post(_CONTENT, headers=csrf(client), json=content)
    assert created.status_code == 201, created.text
    draft = created.json()
    assert draft["release_languages"] == ["de-DE"]
    await _approve_original(client, f"{_CONTENT}/{draft['id']}")
    assert await _process(client) == 0
    assert len(configured_translator.requests) == len(languages) - 1
