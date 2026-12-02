from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_TEXTS = {Language.EN: "Market research.", Language.SR_LATN: "Istraživanje tržišta."}


class TranslationFixture:
    provider = "controlled-test-translator"

    def __init__(self) -> None:
        self.requests: list[TranslationRequest] = []
        self.edit_with: tuple[AsyncClient, str] | None = None

    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        if request.target_language is Language.EN and self.edit_with is not None:
            client, url = self.edit_with
            self.edit_with = None
            current = await client.get(url)
            assert current.status_code == 200, current.text
            edited = await client.patch(
                url,
                headers=csrf(client),
                json={
                    "version": current.json()["version"],
                    "language": "en",
                    "text": "Manual English.",
                },
            )
            assert edited.status_code == 200, edited.text
        return TranslationResult(
            target_language=request.target_language, text=_TEXTS[request.target_language]
        )


@pytest.fixture
def translator() -> TranslationFixture:
    return TranslationFixture()


@pytest.fixture
async def translation_client(
    migrated_schema: Settings, translator: TranslationFixture
) -> AsyncIterator[AsyncClient]:
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(
        configured,
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        translation_provider=translator,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _process(client: AsyncClient) -> int:
    drift = int(utc_now().timestamp()) - int(NOW.timestamp())
    response = await client.post("/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift))
    assert response.status_code == 200, response.text
    assert response.json()["failed"] == 0, response.text
    return int(response.json()["succeeded"])


async def test_signed_tick_writes_versioned_translations(
    translation_client: AsyncClient, translator: TranslationFixture
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "text": "Исследование рынка.",
            "url": "https://research.example.test/original",
            "source_name": "Publisher name",
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}"
    request = {"version": draft["version"]}
    repeated = [
        await client.post(url + "/translations", headers=csrf(client), json=request)
        for _ in range(2)
    ]
    assert [result.status_code for result in repeated] == [202, 202]
    assert repeated[0].json() == repeated[1].json()
    assert len(set(repeated[0].json()["job_ids"])) == 2
    assert (await client.get(url)).json()["version"] == 1
    assert await _process(client) == 2
    assert len(translator.requests) == 2
    for received in translator.requests:
        assert received.model_dump() == {
            "source_language": Language.RU,
            "target_language": received.target_language,
            "text": "Исследование рынка.",
            "schema_version": 1,
            "prompt_version": "v1",
        }
    ready = (await client.get(url)).json()
    versions = {item["language"]: item for item in ready["revisions"]}
    original_id = versions["ru"]["id"]
    assert ready["version"] == 3 and versions["ru"]["translation_provider"] is None
    for language, text in _TEXTS.items():
        assert versions[language]["text"] == text
        assert versions[language]["original_revision_id"] == original_id
        assert versions[language]["translation_provider"] == translator.provider
    follow_up = await client.post(
        url + "/translations", headers=csrf(client), json={"version": ready["version"]}
    )
    assert follow_up.status_code == 202 and follow_up.json()["job_ids"] == []

    edited = await client.patch(
        url,
        headers=csrf(client),
        json={"version": ready["version"], "language": "ru", "text": "Уточнённый оригинал."},
    )
    assert edited.status_code == 200, edited.text
    assert sum(item["stale"] for item in edited.json()["revisions"]) == 2
    assert await _process(client) == 2
    final = (await client.get(url)).json()
    versions = {item["language"]: item for item in final["revisions"]}
    assert all(not item["stale"] for item in versions.values())
    assert versions["en"]["original_revision_id"] == versions["ru"]["id"] != original_id


async def test_manual_translation_wins_during_provider_call(
    translation_client: AsyncClient, translator: TranslationFixture
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Обновление."}
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}"
    translator.edit_with = (client, url)
    assert await _process(client) == 2
    revisions = (await client.get(url + "/revisions")).json()
    english = [item for item in revisions if item["language"] == "en"]
    assert len(english) == 1
    assert english[0]["text"] == "Manual English."
    assert english[0]["translation_provider"] is None
