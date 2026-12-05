from uuid import UUID

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_editorial_bot_ingress import (
    _EDITOR,
    _INBOX,
    _TELEGRAM,
    _WEBHOOK,
    _actor,
    _message,
    _origin,
)
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_fact_check import Checker
from test_editorial_translation import _accept_original
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login
from test_translation_source_policy import _admissions, _permissions, _Provider, _set_permissions

from aelev_media_engine.ai.budget import AiBudget
from aelev_media_engine.ai.editorial import OpenAIEditorialProvider
from aelev_media_engine.ai.responses import OpenAIResponses
from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.editorial.fact_check import (
    FactCheckRequest,
    FactCheckResult,
    Finding,
    OfficialEvidence,
    PrimaryReport,
    build_fact_check_handler,
)
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.material_probe import LinkedArticle, TelegramMaterial
from aelev_media_engine.editorial.models import Language, MaterialLanguage
from aelev_media_engine.editorial.review_models import CheckVerdict, FactCheckReport
from aelev_media_engine.editorial.service import ExternalMaterial
from aelev_media_engine.editorial.translation import build_translation_handler
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.editorial_bot.intake import make_forwarded_draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import Role, SecurityAudit
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft, SourceKind, SourceUpdate
from aelev_media_engine.sources.service import register_source, set_source_enabled, update_source
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_ARTICLE = "https://research.example.test/article"
_RELATED = "https://research.example.test/other"


async def _create_forwarded_comment(
    client: AsyncClient,
    sessions: Sessions,
    *,
    allow_model: bool,
    text: str = "Автор пишет: «Исходная выборка покрывает один рынок».",
) -> tuple[UUID, UUID, Principal]:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor = await _actor(client, "editor", "editor", _EDITOR)
    editor = Principal(actor, "editor", _EDITOR, frozenset({Role.EDITOR}))
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="telegram",
                url="https://t.me/markets",
                external_id="@markets",
                display_name="Рынки",
            ),
            principal=editor,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=_permissions(allow_model)),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        source_id = source.id

    response = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(301, forward_origin=_origin(utc_now()))
    )
    assert response.status_code == 200, response.text
    [forward] = (await client.get(_INBOX)).json()
    async with sessions.begin() as session:
        draft = await make_forwarded_draft(
            session,
            editor,
            UUID(forward["id"]),
            language=Language.RU,
            text=text,
            material=ExternalMaterial(article_url=_ARTICLE, language=MaterialLanguage.EN),
        )
        assert draft.source_revision_id is None
        return draft.id, source_id, editor


async def _register_article(sessions: Sessions, editor: Principal) -> UUID:
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(adapter="web", url=_ARTICLE, external_id="report", display_name="Report"),
            principal=editor,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=_permissions(True)),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        return source.id


async def test_manual_forward_comment_never_reaches_checker_when_source_blocks_model(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    draft_id, _, _ = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=False
    )
    checker = Checker()
    result = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(checker)}
    )

    assert result.claimed == 1 and result.succeeded == 1
    assert checker.searches == [] and checker.checks == []
    async with database_sessions() as session:
        assert (
            await session.scalar(
                select(SecurityAudit.id).where(
                    SecurityAudit.action.in_(
                        ("fact_check.evidence_admitted", "fact_check.model_admitted")
                    )
                )
            )
            is None
        )
        assert (
            await session.scalar(
                select(FactCheckReport.id).where(FactCheckReport.draft_id == draft_id)
            )
            is None
        )


@pytest.mark.parametrize("revoked_source", ("telegram", "article"))
async def test_queued_forward_translations_stop_on_source_permission_revoke(
    editorial_bot_client: AsyncClient, database_sessions: Sessions, revoked_source: str
) -> None:
    draft_id, source_id, editor = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=True
    )
    if revoked_source == "article":
        source_id = await _register_article(database_sessions, editor)
    draft_url = f"/api/v1/content/{draft_id}"
    await _accept_original(editorial_bot_client, database_sessions, draft_url)
    await _set_permissions(database_sessions, source_id, editor, model=False)

    provider = _Provider()
    result = await run_batch(
        database_sessions, {TRANSLATION_KIND: build_translation_handler(provider)}
    )

    assert result.claimed == 2 and result.succeeded == 2
    assert provider.requests == []
    assert await _admissions(database_sessions) == set()
    draft = (await editorial_bot_client.get(draft_url)).json()
    assert [revision["language"] for revision in draft["revisions"]] == ["ru"]


@pytest.mark.parametrize("scenario", ("exact", "other", "revoke"))
async def test_report_evidence_follows_exact_forward_and_current_article_policy(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    _, _, editor = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=True
    )
    article_source_id = await _register_article(database_sessions, editor)

    async def original(source_url: str, _published: object) -> TelegramMaterial:
        assert source_url == "https://t.me/markets/187"
        return TelegramMaterial(
            "Source announcement",
            (_ARTICLE, _RELATED),
            primary_article_url=_RELATED if scenario == "other" else _ARTICLE,
        )

    monkeypatch.setattr(
        "aelev_media_engine.editorial.fact_check.read_forwarded_telegram_material", original
    )

    class ReportChecker(Checker):
        reports: list[PrimaryReport]
        checked_urls: list[str]

        def __init__(self) -> None:
            super().__init__()
            self.reports = []
            self.checked_urls = []

        async def read_primary_report(self, report: PrimaryReport) -> OfficialEvidence:
            self.reports.append(report)
            if scenario == "revoke":
                await _set_permissions(database_sessions, article_source_id, editor, model=False)
            return OfficialEvidence(
                url=report.url, acquired_at=utc_now(), excerpt="The study followed one market."
            )

        async def check(
            self, request: FactCheckRequest, evidence: tuple[OfficialEvidence, ...]
        ) -> FactCheckResult:
            self.checks.append(request)
            self.checked_urls.extend(item.url for item in evidence)
            return FactCheckResult(
                language=request.language, verdict=CheckVerdict.PASSED, findings=()
            )

    checker = ReportChecker()
    result = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(checker)}
    )
    assert result.succeeded == 1
    assert checker.reports == (
        [] if scenario == "other" else [PrimaryReport(url=_ARTICLE, registered=True)]
    )
    assert len(checker.searches) == len(checker.checks) == (0 if scenario == "revoke" else 1)
    assert (_ARTICLE in checker.checked_urls) is (scenario == "exact")


@pytest.mark.parametrize(
    ("scenario", "claim", "model_verdict", "expected"),
    (
        ("article", "На Луне живут зелёные человечки.", CheckVerdict.PASSED, CheckVerdict.WARNING),
        ("aliases", "На Луне живут зелёные человечки.", CheckVerdict.PASSED, CheckVerdict.WARNING),
        ("redirect", "На Луне живут зелёные человечки.", CheckVerdict.PASSED, CheckVerdict.WARNING),
        ("copy", "На Луне живут зелёные человечки.", CheckVerdict.PASSED, CheckVerdict.WARNING),
        (
            "source_rebuttal",
            "Apollo 11 достиг Луны в июле 1969 года.",
            CheckVerdict.FAILED,
            CheckVerdict.WARNING,
        ),
        (
            "confirmed",
            "Apollo 11 достиг Луны в июле 1969 года.",
            CheckVerdict.PASSED,
            CheckVerdict.PASSED,
        ),
        (
            "contradicted",
            "Apollo 11 впервые достиг Луны в 2000 году.",
            CheckVerdict.FAILED,
            CheckVerdict.FAILED,
        ),
    ),
)
async def test_forwarded_fact_check_requires_independent_readable_support(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    claim: str,
    model_verdict: CheckVerdict,
    expected: CheckVerdict,
) -> None:
    draft_id, _, _ = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=True, text=claim
    )

    async def original(source_url: str, _published: object) -> TelegramMaterial:
        assert source_url == "https://t.me/markets/187"
        return TelegramMaterial(claim, (_ARTICLE,), primary_article_url=_ARTICLE)

    monkeypatch.setattr(
        "aelev_media_engine.editorial.fact_check.read_forwarded_telegram_material", original
    )

    official = "https://www.nasa.gov/mission/apollo-11/"
    secondary_evidence = {
        "aliases": (
            OfficialEvidence(
                url="https://api.research.example.test/article?utm_source=search",
                acquired_at=utc_now(),
                excerpt="Пересказ той же статьи.",
            ),
            OfficialEvidence(
                url="https://telegram.me/markets/187?single", acquired_at=utc_now(), excerpt=claim
            ),
        ),
        "redirect": (
            OfficialEvidence(
                url=official, canonical_url=_ARTICLE, acquired_at=utc_now(), excerpt=claim
            ),
        ),
        "copy": (
            OfficialEvidence(
                url=official,
                acquired_at=utc_now(),
                excerpt="На  Луне живут\nзелёные человечки.",
            ),
        ),
    }.get(scenario, ())
    if expected is not CheckVerdict.WARNING:
        secondary_evidence = (
            OfficialEvidence(
                url=official,
                acquired_at=utc_now(),
                excerpt="Apollo 11 landed on the Moon on July 20, 1969.",
            ),
        )

    class ReportChecker:
        async def read_primary_report(self, report: PrimaryReport) -> OfficialEvidence:
            article_text = (
                "Посадка состоялась в августе." if scenario == "source_rebuttal" else claim
            )
            return OfficialEvidence(url=report.url, acquired_at=utc_now(), excerpt=article_text)

        async def find_evidence(self, request: FactCheckRequest) -> tuple[OfficialEvidence, ...]:
            assert request.origin_urls == ("https://t.me/markets/187", _ARTICLE)
            return secondary_evidence

        async def check(
            self, request: FactCheckRequest, evidence: tuple[OfficialEvidence, ...]
        ) -> FactCheckResult:
            assert [item.url for item in evidence] == [
                _ARTICLE,
                *(item.url for item in secondary_evidence),
            ]
            return FactCheckResult(
                language=request.language,
                verdict=model_verdict,
                findings=(
                    Finding(
                        assertion=claim,
                        verdict=model_verdict,
                        note="Проверено по указанному документу.",
                        evidence_urls=tuple(item.url for item in evidence),
                        citation_excerpt=claim,
                    ),
                ),
            )

    result = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(ReportChecker())}
    )
    assert result.succeeded == 1
    async with database_sessions() as session:
        report = await session.scalar(
            select(FactCheckReport).where(FactCheckReport.draft_id == draft_id)
        )
    assert report is not None and report.verdict == expected
    [finding] = report.findings
    assert finding["assertion"] == claim
    assert finding["verdict"] == expected
    expected_urls = [] if expected is CheckVerdict.WARNING else [official]
    assert finding["evidence_urls"] == expected_urls
    assert [item["url"] for item in report.evidence] == expected_urls
    assert finding.get("citation_excerpt") == (claim if expected is CheckVerdict.PASSED else None)

    if expected is CheckVerdict.FAILED:
        review_url = f"/api/v1/content/{draft_id}/review"
        review = (await editorial_bot_client.get(review_url)).json()
        response = await editorial_bot_client.post(
            review_url,
            headers=csrf(editorial_bot_client),
            json={
                "decision": "accepted",
                "expected_version": review["version"],
                "expected_review_token": review["review_token"],
                "include_fact_citations": False,
            },
        )
        assert response.status_code == 409, response.text
        assert (await editorial_bot_client.get(review_url)).json()["original_decision"] is None


async def test_primary_report_loader_requires_allowlisted_host_or_exact_registration(
    database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = OpenAIEditorialProvider(
        OpenAISettings(evidence_domains=("research.example.test",)),
        OpenAIResponses(SecretStr("controlled-test-key")),
        AiBudget(database_sessions, monthly_limit_microusd=1_000_000),
    )
    another_report = "https://external.example.test/report"
    reads: list[str] = []

    async def read(url: str) -> LinkedArticle:
        reads.append(url)
        return LinkedArticle("Primary research", "The researchers measured three signals.", None)

    monkeypatch.setattr("aelev_media_engine.ai.editorial.read_linked_article", read)

    untrusted = await provider.read_primary_report(
        PrimaryReport(url=another_report, registered=False)
    )
    allowlisted = await provider.read_primary_report(PrimaryReport(url=_ARTICLE, registered=False))
    registered = await provider.read_primary_report(
        PrimaryReport(url=another_report, registered=True)
    )

    assert untrusted is None
    assert allowlisted is not None and allowlisted.url == _ARTICLE
    assert registered is not None and registered.url == another_report
    assert reads == [_ARTICLE, another_report]
