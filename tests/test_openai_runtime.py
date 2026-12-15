import json
from collections.abc import AsyncIterator
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_translation import _request_own_release
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.ai import editorial
from aelev_media_engine.ai.budget import AiBudget, AiUsage, AiUsageState
from aelev_media_engine.ai.responses import OpenAIResponses, ReasoningEffort, ResponsesResult
from aelev_media_engine.ai.settings import DEFAULT_MODEL, OpenAISettings, microusd
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.fact_check import (
    FactCheckRequest,
    OfficialEvidence,
    PrimaryReport,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review_models import CheckVerdict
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
    price = settings.price(settings.translation_model)
    assert price is not None and price.cost_microusd(100, 10) == 56
    assert "controlled-test-key" not in repr(settings)


async def test_fact_search_excludes_origin_and_checks_claim_against_independent_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = "https://t.me/research/46"
    article = "https://research.example/article"
    same_publisher = "https://news.research.example/report"
    unrelated = "https://nasa.gov/uncited"
    document = "https://www.nasa.gov/history/apollo-11/"
    canonical = "https://www.nasa.gov/history/apollo-11-mission/"
    claim = "Apollo 11 prvi put je sleteo na Mesec 2000. godine."
    quote = "Apollo 11 landed on the Moon on July 20, 1969."
    request = FactCheckRequest(
        language=Language.SR_LATN,
        text=claim,
        origin_urls=(post, article),
        primary_report=PrimaryReport(url=article, registered=True),
    )
    provider = editorial.OpenAIEditorialProvider(
        OpenAISettings(evidence_domains=("research.example", "nasa.gov")),
        OpenAIResponses(SecretStr("test-key")),
        AiBudget(async_sessionmaker()),
    )
    fetches: list[str] = []

    async def search(**parameters: object) -> ResponsesResult:
        assert parameters["search_domains"] == ("nasa.gov",)
        instructions = str(parameters["instructions"])
        assert "Search for each claim" in instructions
        assert "evidence that contradicts the claim" in instructions
        assert parameters["data"] == {"language": "sr-Latn", "title": None, "text": claim}
        return ResponsesResult(
            DEFAULT_MODEL,
            {"urls": [article, same_publisher, unrelated, document]},
            20,
            10,
            (article, same_publisher, document),
            1,
        )

    async def fetch(scope: CredentialScope, endpoint: str, **options: object) -> ExternalResponse:
        assert scope.provider == "evidence"
        assert options["allowed_origins"] == ("https://www.nasa.gov",)
        fetches.append(endpoint)
        return ExternalResponse(
            status_code=200,
            content_type="text/html",
            headers={"content-type": "text/html; charset=utf-8"},
            body=(
                f'<html><head><link rel="canonical" href="{canonical}"></head>'
                f"<body><main><p>{quote}</p></main></body></html>"
            ).encode(),
            url=endpoint,
        )

    monkeypatch.setattr(provider, "_structured", search)
    monkeypatch.setattr(editorial, "request_external", fetch)
    evidence = await provider.find_evidence(request)
    assert fetches == [document]
    assert len(evidence) == 1 and evidence[0].canonical_url == canonical

    model_quote = quote
    model_verdict = "failed"

    async def check(**parameters: object) -> ResponsesResult:
        instructions = str(parameters["instructions"])
        assert "Latin script for sr-Latn" in instructions
        assert "only when independent primary evidence directly supports it" in instructions
        assert "when independent primary evidence directly contradicts the claim" in instructions
        assert "Use warning when the original is the only source" in instructions
        assert "Copy at least 16 and at most 1,000 characters into evidence_quotes" in instructions
        assert parameters["data"] == {
            "language": "sr-Latn",
            "title": None,
            "text": claim,
            "evidence": [
                {"url": article, "excerpt": claim, "source_role": "origin_context"},
                {"url": document, "excerpt": quote, "source_role": "independent_candidate"},
            ],
        }
        return ResponsesResult(
            DEFAULT_MODEL,
            {
                "language": "sr-Latn",
                "verdict": model_verdict,
                "findings": [
                    {
                        "assertion": claim,
                        "verdict": model_verdict,
                        "note": "NASA navodi da je Apollo 11 sleteo na Mesec u julu 1969.",
                        "evidence_urls": [document],
                        "evidence_quotes": [{"url": document, "excerpt": model_quote}],
                        "citation_excerpt": claim if model_verdict == "passed" else None,
                    },
                ],
            },
            30,
            25,
            (),
            0,
        )

    monkeypatch.setattr(provider, "_structured", check)
    origin = OfficialEvidence(url=article, acquired_at=utc_now(), excerpt=claim)
    result = await provider.check(request, (origin, *evidence))
    assert result.verdict is CheckVerdict.FAILED
    assert result.findings[0].evidence_urls == (document,)

    model_quote = "Apollo 11 landed on the Moon on July 20, 2000."
    for verdict in ("passed", "failed"):
        model_verdict = verdict
        unverified = await provider.check(request, (origin, *evidence))
        assert unverified.verdict is CheckVerdict.WARNING
        assert unverified.findings[0].verdict is CheckVerdict.WARNING
        assert unverified.findings[0].evidence_urls == ()
        assert unverified.findings[0].citation_excerpt is None


def test_unverified_quote_on_a_configured_language_preserves_the_warning() -> None:
    finding = editorial._OpenAIFinding(
        assertion="Die Serie enthält zwölf Beobachtungen.",
        verdict=CheckVerdict.PASSED,
        note="Die Beobachtungen wurden gezählt.",
        evidence_urls=(),
        evidence_quotes=(),
        citation_excerpt="Die Serie enthält zwölf Beobachtungen.",
    )
    result = finding.verified({}, Language("de-DE"))
    assert result.verdict is CheckVerdict.WARNING
    assert result.note == "This finding has no verified quote from an independent source."
    assert result.evidence_urls == ()


async def test_fact_search_skips_provider_without_independent_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article = "https://www.research.example/article"
    provider = editorial.OpenAIEditorialProvider(
        OpenAISettings(evidence_domains=("research.example",)),
        OpenAIResponses(SecretStr("test-key")),
        AiBudget(async_sessionmaker()),
    )

    async def search(**_parameters: object) -> ResponsesResult:
        pytest.fail("Fact search must not call the provider without independent domains")

    monkeypatch.setattr(provider, "_structured", search)
    request = FactCheckRequest(
        language=Language.EN,
        text="The article makes a claim.",
        origin_urls=(article,),
    )
    assert await provider.find_evidence(request) == ()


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
        reasoning_effort: ReasoningEffort | None,
        wait_for_result: bool,
    ) -> ResponsesResult:
        assert not wait_for_result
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
        elif schema_name == "aelev_fact_check_v4":
            assert not web_search and not allowed_domains
            assert payload["title"] == _TITLES[payload["language"]]
            assert payload["evidence"] == [
                {"url": _LINK, "excerpt": _POST, "source_role": "independent_candidate"}
            ]
            definitions = schema["$defs"]
            assert isinstance(definitions, dict)
            required = definitions["_OpenAIFinding"]["required"]
            assert "citation_excerpt" in required and "evidence_quotes" in required
            result = {
                "language": payload["language"],
                "verdict": "passed",
                "findings": [
                    {
                        "assertion": payload["text"],
                        "verdict": "passed",
                        "note": "Подтверждено по источнику.",
                        "evidence_urls": [_LINK],
                        "evidence_quotes": [{"url": _LINK, "excerpt": _POST}],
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
    from test_editorial_images import ImageStorageFixture

    app = create_app(
        configured,
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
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
@pytest.mark.usefixtures("daily_backup_done")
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
    assert openai_calls == ["aelev_evidence_v2", "aelev_fact_check_v4"]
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
    waiting = await _tick(client)
    assert waiting["claimed"] == 0
    assert openai_calls == ["aelev_evidence_v2", "aelev_fact_check_v4"]
    await _request_own_release(client, created.json()["id"])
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
        item.schema_version == 4 and item.prompt_version == "v6"
        for item in usage
        if item.task == "fact_check"
    )
    assert all(item.prompt_version == "v4" for item in usage if item.task == "evidence")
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
@pytest.mark.parametrize("budget", ["0", "0.000001"])
@pytest.mark.usefixtures("daily_backup_done")
async def test_report_budget_keeps_queue_running(
    runtime_client: AsyncClient,
    openai_calls: list[str],
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_MONTHLY_BUDGET_USD", budget)
    app = create_app(
        migrated_schema, inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET))
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        created = await runtime_client.post(
            "/api/v1/content",
            headers=csrf(runtime_client),
            json={"language": "en", "title": _TITLES["en"], "text": _POST},
        )
        assert created.status_code == 201, created.text
        result = await _tick(client)
        assert result["claimed"] == result["succeeded"] == 1
        client.cookies.update(runtime_client.cookies)
        report = await client.get("/api/v1/analytics/ai-spending")
        assert report.status_code == 200
    assert openai_calls == ["aelev_evidence_v2", "aelev_fact_check_v4"]
    assert Decimal(report.json()["monthly_budget_usd"]) == Decimal(budget)
    assert Decimal(report.json()["estimated_spending_usd"]) > Decimal(budget)
    async with database_sessions() as session:
        assert len(list(await session.scalars(select(AiUsage)))) == 2
        job = await session.scalar(select(Job))
        assert job is not None and job.state == JobState.SUCCEEDED


def test_custom_endpoint_keeps_its_model_for_changelog_selection() -> None:
    settings = OpenAISettings(api_base="https://example.org/v1", development_news_model="local")
    assert settings.development_editor_model == "local"
    assert OpenAISettings(api_base="https://example.org/v1").development_news_model == DEFAULT_MODEL
    luna = OpenAISettings(development_news_model=DEFAULT_MODEL)
    assert luna.development.effort(editor=False) == "none"


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("editor_model", "writer_effort"),
    [(DEFAULT_MODEL, None), ("gpt-6.2-sol", None), ("gpt-6.3-astra", "medium")],
)
async def test_development_editor_and_writer_use_separate_calls_and_accounting(
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    editor_model: str,
    writer_effort: str | None,
) -> None:
    from aelev_media_engine.editorial.development_news import (
        DevelopmentNewsRequest,
        DevelopmentSelectionRequest,
        PriorChange,
    )

    monkeypatch.delenv("AELEV_MEDIA_OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_NEWS_MODEL", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_EDITOR_EFFORT", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_NEWS_EFFORT", raising=False)
    if writer_effort:
        monkeypatch.setenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_NEWS_EFFORT", writer_effort)
        monkeypatch.setenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_EDITOR_EFFORT", "xhigh")
    if editor_model != "gpt-6.2-sol":
        monkeypatch.setenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_EDITOR_MODEL", editor_model)
    else:
        monkeypatch.delenv("AELEV_MEDIA_OPENAI_DEVELOPMENT_EDITOR_MODEL", raising=False)
    settings = OpenAISettings.from_environment()
    client = OpenAIResponses(SecretStr("test-key"))
    provider = editorial.OpenAIEditorialProvider(settings, client, AiBudget(database_sessions))
    cause = "При обновлении переводчик заменял настройки оператора значениями из общего файла."
    solution = "Теперь обновление меняет только заводские настройки переводчика."
    excerpt = f"{cause} {solution} Операторские overrides и очередь сохраняются."
    change = PriorChange("2026-11-05", "Старая запись", uuid4())
    request = DevelopmentSelectionRequest(Language.RU, _LINK, NOW, excerpt, (change,))
    calls = []

    async def simulate(**values: object) -> ResponsesResult:
        data = json.loads(str(values["input_text"]))
        assert values["wait_for_result"] is True
        assert not values["web_search"]
        model = str(values["model"])
        calls.append((model, values["reasoning_effort"]))
        answer: dict[str, object]
        if values["schema_name"] == "aelev_development_editor_v2":
            assert values["max_output_tokens"] == (
                16_384 if editor_model == "gpt-6.2-sol" else 2048
            )
            assert data["previous"] == [
                {"number": 1, "date": change.date, "excerpt": change.excerpt, "can_merge": True}
            ]
            assert str(change.draft_id) not in str(data)
            assert "What went wrong" in str(values["instructions"])
            assert "evidence of the gain" in str(values["instructions"])
            assert editorial._DEVELOPMENT_STYLE_EXAMPLE not in str(values["instructions"])
            answer = dict(
                action="PUBLISH",
                brief=dict(
                    assumption=cause,
                    motivation=cause,
                    consequence=cause,
                    gain=solution,
                    lesson=solution,
                ),
                reason="Что сохранится при обновлении переводчика.",
                evidence_excerpt=excerpt,
                merge_with=None,
            )
        elif values["schema_name"] == "aelev_development_review_v1":
            assert data["title"] and data["post"] and "feedback" not in data
            assert "independent literary editor" in str(values["instructions"])
            assert data["citations"]["cause_excerpt"] == cause
            answer = dict(
                interest=90,
                clarity=90,
                usefulness=90,
                gain=90,
                style=90,
                headline=90,
                supported=True,
                advice_fits=True,
                duplicate_of=None,
                feedback="Пример и вывод связаны.",
            )
        else:
            assert data["brief"]["motivation"] == cause
            assert data["selected_passage"] == excerpt and "previous" not in data
            assert values["max_output_tokens"] == (4096 if writer_effort else 16_384)
            assert data["photo_length"] == {
                "minimum": 512,
                "maximum": 1024 - len(_LINK) - len("\n\nDevelopment\n\n"),
                "unit": "utf16_units",
            }
            assert "по умолчанию" in str(values["instructions"])
            assert "Keep evidence_excerpt verbatim" in str(values["instructions"])
            assert editorial._DEVELOPMENT_STYLE_EXAMPLE in str(values["instructions"])
            assert "same failure mechanism" in str(values["instructions"])
            assert "Graphify" not in str(data)
            assert data["changelog"] == excerpt
            assert values["schema_name"] == "aelev_development_news_v6"
            assert "unconfirmed_impact" in str(values["instructions"])
            answer = dict(
                language="ru",
                assessment="significant",
                story=dict(
                    title="Как сохранить настройки при обновлении переводчика",
                    goal="Оператору важно обновить переводчик и сохранить свои настройки.",
                    problem="При обновлении программа сбрасывала их.",
                    cause="Программа заменяла их значениями из общего файла.",
                    solution=(
                        "Разработчики ограничили область обновления. Теперь оно меняет только "
                        "значения по умолчанию."
                    ),
                    current_behavior=(
                        "Если оператор уже выбрал своё значение, переводчик сохраняет его при "
                        "обновлении. Очередь заданий тоже сохраняется."
                    ),
                    project_gain="Оператору больше не приходится заново настраивать переводчик.",
                    advice_reason=(
                        "Тест со стандартными значениями пропустит сброс настроек пользователя."
                    ),
                    advice=(
                        "Перед обновлением измените одну настройку, а вторую оставьте без "
                        "изменений. Проверьте, что новое значение получила только вторая."
                    ),
                    context_citations=[],
                    cause_excerpt=cause,
                    solution_excerpt=solution,
                    gain_excerpt="Операторские overrides и очередь сохраняются.",
                ),
                evidence_excerpt=excerpt,
            )
        return ResponsesResult(model, answer, 100, 10, (), 0)

    async def admit() -> bool:
        return True

    monkeypatch.setattr(client, "request_structured", simulate)
    result = await provider.select_development_news(request, admit)
    assert result and result.action == "PUBLISH"
    from aelev_media_engine.publication.development_length import development_length

    length = development_length({"telegram", "viber"}, Language.RU, _LINK)
    writing = DevelopmentNewsRequest(
        Language.RU, _LINK, NOW, excerpt, result.reason, excerpt, length, brief=result.brief
    )
    draft = await provider.propose_development_news(writing, admit)
    assert draft and draft.evidence_excerpt == excerpt
    draft.check(writing)
    assert draft.story and "по умолчанию" in draft.story.solution
    effort = {"gpt-6.2-sol": "xhigh", "gpt-6.3-astra": "xhigh", DEFAULT_MODEL: "low"}[editor_model]
    from aelev_media_engine.editorial.development_news import StoryReviewRequest

    review = await provider.review_development_news(
        StoryReviewRequest(writing, draft.story, ()), admit
    )
    assert review and review.accepted
    assert calls == [
        (editor_model, effort),
        ("gpt-6.2-sol", writer_effort or "xhigh"),
        ("gpt-6.2-sol", "xhigh"),
    ]
    async with database_sessions() as session:
        usage = await session.scalars(select(AiUsage).where(AiUsage.task == "development_news"))
        assert {item.prompt_version: item.actual_microusd for item in usage} == {
            "editor-v5": {"gpt-6.2-sol": 350, "gpt-6.3-astra": 1400, DEFAULT_MODEL: 18}[
                editor_model
            ],
            "writer-v9": 350,
            "reviewer-v1": 350,
        }
