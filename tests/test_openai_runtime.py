import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.ai import editorial
from aelev_media_engine.ai.budget import AiUsage, AiUsageState
from aelev_media_engine.ai.responses import OpenAIResponses, ResponsesResult
from aelev_media_engine.ai.settings import DEFAULT_MODEL, OpenAISettings, microusd
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse

_POST = "HTML is the Web's markup language."
_TITLES = {"en": "HTML", "ru": "Язык HTML", "sr-Latn": "Jezik HTML"}
_LINK = "https://www.w3.org/html/"
_NONSOURCE = "https://not-an-official-source.example/html"
_UNCITED = "https://www.w3.org/uncited/"
_TRANSLATIONS = {
    "ru": "HTML — язык разметки веба.",
    "sr-Latn": "HTML je jezik za označavanje veba.",
}


def test_openai_reads_models_limits_and_domains_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_API_KEY", "controlled-test-key")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_TRANSLATION_MODEL", "custom-translation")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_MONTHLY_BUDGET_USD", "1.25")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_TASK_LIMITS_USD", '{"fact_check":"0.20"}')
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_EVIDENCE_DOMAINS", " W3.ORG, docs.python.org ")
    monkeypatch.setenv(
        "AELEV_MEDIA_OPENAI_MODEL_PRICES",
        '{"custom-translation":{"input_usd_per_million":"0.40","output_usd_per_million":"1.60"}}',
    )
    settings = OpenAISettings.from_environment()
    assert settings.translation_model == "custom-translation"
    assert settings.fact_check_model == settings.evidence_model == DEFAULT_MODEL
    assert microusd(settings.monthly_budget_usd) == 1_250_000
    assert microusd(settings.task_limits_usd["fact_check"]) == 200_000
    assert settings.evidence_domains == ("w3.org", "docs.python.org")
    assert settings.price(settings.translation_model).cost_microusd(100, 10) == 56
    assert "controlled-test-key" not in repr(settings)


@pytest.fixture
def openai_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_API_KEY", "controlled-test-key")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_EVIDENCE_DOMAINS", "w3.org")
    calls: list[str] = []

    async def request(
        _instance: OpenAIResponses,
        *,
        model: str,
        instructions: str,
        input_text: str,
        schema_name: str,
        schema: dict[str, object],
        max_output_tokens: int,
        web_search: bool,
        allowed_domains: tuple[str, ...],
        reasoning_effort: Literal["none", "low"] | None,
    ) -> ResponsesResult:
        calls.append(schema_name)
        assert instructions and schema and max_output_tokens > 0
        assert model == DEFAULT_MODEL
        assert reasoning_effort == ("low" if web_search else "none")
        payload = json.loads(input_text)
        result: dict[str, object]
        if schema_name == "aelev_evidence_v2":
            assert web_search and allowed_domains == ("w3.org",)
            assert set(payload) == {"language", "title", "text"}
            assert payload["title"] == _TITLES[payload["language"]]
            result = {"urls": [_NONSOURCE, _UNCITED, _LINK]}
        elif schema_name == "aelev_fact_check_v3":
            assert not web_search and not allowed_domains
            assert payload["title"] == _TITLES[payload["language"]]
            assert payload["evidence"] == [{"url": _LINK, "excerpt": _POST}]
            definitions = schema["$defs"]
            assert isinstance(definitions, dict)
            assert "citation_excerpt" in definitions["Finding"]["required"]
            result = {
                "language": payload["language"],
                "verdict": "passed",
                "findings": [
                    {
                        "assertion": payload["text"],
                        "verdict": "passed",
                        "note": "Подтверждено по источнику.",
                        "evidence_urls": [_LINK],
                        "citation_excerpt": payload["text"],
                    },
                ],
            }
        else:
            assert schema_name == "aelev_translation_v2" and not web_search
            assert set(payload) == {"source_language", "target_language", "title", "text"}
            assert payload["title"] == _TITLES[payload["source_language"]]
            assert schema["required"] == ["target_language", "title", "text"]
            assert schema["additionalProperties"] is False
            result = {
                "target_language": payload["target_language"],
                "title": _TITLES[payload["target_language"]],
                "text": _TRANSLATIONS[payload["target_language"]],
            }
        return ResponsesResult(
            model=model,
            data=result,
            input_tokens=100,
            output_tokens=25,
            sources=(_LINK, _NONSOURCE) if web_search else (),
            web_search_calls=int(web_search),
        )

    async def web(scope: CredentialScope, endpoint: str, **options: object) -> ExternalResponse:
        assert endpoint == _LINK and scope.provider == "evidence"
        assert options["allowed_origins"] == ("https://www.w3.org",)
        return ExternalResponse(
            status_code=200,
            content_type="text/html",
            headers={"content-type": "text/html; charset=utf-8"},
            body=("<html><body><main><p>" + _POST + "</p></main></body></html>").encode(),
            url=endpoint,
        )

    monkeypatch.setattr(OpenAIResponses, "request_structured", request)
    monkeypatch.setattr(editorial, "request_external", web)
    return calls


@pytest.fixture
async def runtime_client(
    migrated_schema: Settings, openai_calls: list[str]
) -> AsyncIterator[AsyncClient]:
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(
        configured, inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET))
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _tick(client: AsyncClient) -> dict[str, object]:
    drift = int(utc_now().timestamp()) - int(NOW.timestamp())
    response = await client.post("/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict)
    return payload


@pytest.mark.postgres
async def test_runtime_uses_openai_for_evidence_checks_and_approved_translations(
    runtime_client: AsyncClient,
    openai_calls: list[str],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client = runtime_client
    created = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "en", "title": _TITLES["en"], "text": _POST},
    )
    assert created.status_code == 201, created.text
    draft_url = f"/api/v1/content/{created.json()['id']}"
    original_tick = await _tick(client)
    assert original_tick["succeeded"] == 1 and original_tick["failed"] == 0
    assert openai_calls == ["aelev_evidence_v2", "aelev_fact_check_v3"]
    review = (await client.get(draft_url + "/review")).json()
    assert review["languages"]["en"]["report"]["verdict"] == "passed"
    assert review["languages"]["en"]["title"] == _TITLES["en"]

    accepted = await client.post(
        draft_url + "/review",
        headers=csrf(client),
        json={
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
            "decision": "accepted",
        },
    )
    assert accepted.status_code == 200, accepted.text
    localized_tick = await _tick(client)
    assert localized_tick["succeeded"] == 4 and localized_tick["failed"] == 0
    draft = (await client.get(draft_url)).json()
    versions = {item["language"]: item for item in draft["revisions"]}
    for language, translated in _TRANSLATIONS.items():
        assert versions[language]["translation_provider"] == "openai"
        assert versions[language]["text"] == translated
    reports = (await client.get(draft_url + "/review")).json()["languages"]
    for language, item in reports.items():
        assert item["title"] == versions[language]["title"] == _TITLES[language]
        assert item["report"]["verdict"] == "passed"
        assert item["report"]["findings"][0]["evidence_urls"] == [_LINK]
        assert item["report"]["evidence"][0]["url"] == _LINK
    preview = await client.get(f"/api/v1/approvals/{draft['id']}")
    assert preview.status_code == 200, preview.text
    for language, item in preview.json()["languages"].items():
        assert item["text"] == f"{versions[language]['text']} ({_LINK})"

    async with database_sessions() as session:
        usage = list(await session.scalars(select(AiUsage)))
    assert len(usage) == 8
    assert all(
        item.status == AiUsageState.SETTLED and item.model == DEFAULT_MODEL for item in usage
    )
    assert sum(item.task == "translation" for item in usage) == 2
    assert sum(item.task == "evidence" for item in usage) == 3
    assert sum(item.task == "fact_check" for item in usage) == 3
    assert all(
        item.schema_version == 3 and item.prompt_version == "v3"
        for item in usage
        if item.task == "fact_check"
    )
    assert all(item.input_tokens == 100 and item.output_tokens == 25 for item in usage)
    assert sum(item.actual_microusd or 0 for item in usage) == 30_200

    latest = (await client.get(draft_url + "/review")).json()
    approved = await client.post(
        draft_url + "/review",
        headers=csrf(client),
        json={
            "expected_version": latest["version"],
            "expected_review_token": latest["review_token"],
            "decision": "accepted",
        },
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["decision"]["decision"] == "accepted"

    edited = await client.patch(
        draft_url,
        headers=csrf(client),
        json={
            "version": draft["version"],
            "language": "en",
            "title": "HTML Standard",
            "text": _POST,
        },
    )
    assert edited.status_code == 200, edited.text
    assert [item["language"] for item in edited.json()["revisions"]] == ["en"]
    revised = (await client.get(draft_url + "/review")).json()
    assert revised["stage"] == "original"
    assert revised["decision"] is None and revised["original_decision"] is None
    assert revised["languages"]["en"]["title"] == "HTML Standard"
    for language in _TRANSLATIONS:
        item = revised["languages"][language]
        assert item["state"] == "stale"
        assert item["title"] is None and item["text"] is None


@pytest.mark.postgres
async def test_zero_budget_postpones_the_queue_without_an_openai_request(
    runtime_client: AsyncClient,
    openai_calls: list[str],
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_MONTHLY_BUDGET_USD", "0")
    app = create_app(
        migrated_schema, inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET))
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        created = await runtime_client.post(
            "/api/v1/content", headers=csrf(runtime_client), json={"language": "en", "text": _POST}
        )
        assert created.status_code == 201, created.text
        result = await _tick(client)
        assert result["claimed"] == result["failed"] == 1
    assert openai_calls == []
    async with database_sessions() as session:
        assert list(await session.scalars(select(AiUsage))) == []
        job = await session.scalar(select(Job))
        assert job is not None and job.state == JobState.QUEUED
        next_month = (utc_now().replace(day=1) + timedelta(days=32)).replace(day=1)
        assert job.available_at == datetime(next_month.year, next_month.month, 1, tzinfo=UTC)
