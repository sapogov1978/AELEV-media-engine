from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from conftest import accept_screened_candidate, editor_principal
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_translation import TranslationFixture, _request_own_release
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.citations import publication_text_with_citations
from aelev_media_engine.editorial.fact_check import (
    FactCheckRequest,
    FactCheckResult,
    Finding,
    OfficialEvidence,
    build_fact_check_handler,
)
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.review_models import CheckVerdict, FactCheckReport
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.source_adapters.contracts import SourceBatch
from aelev_media_engine.source_adapters.runtime import SourceSnapshot
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    import_source_batch,
    register_source,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("daily_backup_done")]
_CONTENT = "/api/v1/content"
_COMMENT = "При подготовке отчёта изучили публичную отчётность."
_SOURCE_BODY = "Полный исходный материал источника."
_EVIDENCE_URL = "https://www.sec.gov/edgar/search/"
_EXCERPT = "Search EDGAR filings."


@pytest.mark.parametrize(
    ("text", "excerpt", "verdict", "proof_url"),
    [
        ("Факт. Факт.", "Факт.", CheckVerdict.PASSED, _EVIDENCE_URL),
        ("Описание.", "Утверждение из заголовка.", CheckVerdict.PASSED, _EVIDENCE_URL),
        ("Микропроцесс.", "процесс", CheckVerdict.PASSED, _EVIDENCE_URL),
        ("Факт.", "Факт.", CheckVerdict.WARNING, _EVIDENCE_URL),
        ("Факт.", "Факт.", CheckVerdict.PASSED, "https://unknown.test/report"),
        (f"Факт. ({_EVIDENCE_URL})", "Факт.", CheckVerdict.PASSED, _EVIDENCE_URL),
    ],
)
def test_citations_leave_text_without_an_eligible_link_unchanged(
    text: str, excerpt: str, verdict: CheckVerdict, proof_url: str
) -> None:
    report = FactCheckReport(
        findings=[
            {
                "assertion": excerpt,
                "verdict": verdict,
                "note": "",
                "evidence_urls": [proof_url],
                "citation_excerpt": excerpt,
            }
        ],
        evidence=[
            {
                "url": _EVIDENCE_URL,
                "acquired_at": utc_now().isoformat(),
                "sha256": sha256(_EXCERPT.encode()).hexdigest(),
            }
        ],
    )
    assert publication_text_with_citations(text, report) == text


def test_publication_does_not_add_original_report_as_a_fact_citation() -> None:
    origin_url = "https://example.org/announcement"
    article_url = "https://research.example.org/2026/report"
    text = "Результаты исследования опубликованы."
    report = FactCheckReport(
        findings=[
            {
                "assertion": text,
                "verdict": CheckVerdict.PASSED,
                "note": "",
                "evidence_urls": [article_url],
                "citation_excerpt": text,
            }
        ],
        evidence=[
            {
                "url": article_url,
                "acquired_at": utc_now().isoformat(),
                "sha256": sha256(_EXCERPT.encode()).hexdigest(),
            }
        ],
    )
    assert publication_text_with_citations(text, report, origin_urls=(origin_url,)) == text


class Checker:
    def __init__(self) -> None:
        self.searches: list[FactCheckRequest] = []
        self.checks: list[FactCheckRequest] = []
        self.before_result: Callable[[], Awaitable[None]] | None = None
        self.before_evidence: Callable[[], Awaitable[None]] | None = None
        self.link: str | None = _EVIDENCE_URL
        self.citation_excerpt: str | None = None
        self.return_findings = True
        self.acquired_at = utc_now()

    async def find_evidence(self, request: FactCheckRequest) -> tuple[OfficialEvidence, ...]:
        self.searches.append(request)
        if self.before_evidence is not None:
            await self.before_evidence()
        return (
            OfficialEvidence(url=_EVIDENCE_URL, acquired_at=self.acquired_at, excerpt=_EXCERPT),
        )

    async def check(
        self, request: FactCheckRequest, evidence: tuple[OfficialEvidence, ...]
    ) -> FactCheckResult:
        self.checks.append(request)
        assert [item.url for item in evidence] == [_EVIDENCE_URL]
        if self.before_result is not None:
            await self.before_result()
        return FactCheckResult(
            language=request.language,
            verdict=CheckVerdict.PASSED,
            findings=(
                Finding(
                    assertion=request.text,
                    verdict=CheckVerdict.PASSED,
                    note="Сверено с официальным документом.",
                    evidence_urls=(self.link,) if self.link is not None else (),
                    citation_excerpt=self.citation_excerpt or request.text,
                ),
            )
            if self.return_findings
            else (),
        )


@pytest.fixture
def checker() -> Checker:
    return Checker()


@pytest.fixture
async def fact_client(migrated_schema: Settings, checker: Checker) -> AsyncIterator[AsyncClient]:
    from test_editorial_images import ImageStorageFixture

    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        translation_provider=TranslationFixture(),
        fact_check_provider=checker,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _tick(client: AsyncClient, *, succeeded: int, failed: int = 0) -> None:
    drift = int(utc_now().timestamp()) - int(NOW.timestamp())
    response = await client.post("/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift))
    assert response.status_code == 200, response.text
    status = response.json()
    assert (status["succeeded"], status["failed"]) == (succeeded, failed), status


async def test_check_original_and_generated_localizations(
    fact_client: AsyncClient, checker: Checker
) -> None:
    client = fact_client
    headers = {**csrf(client), "Idempotency-Key": str(uuid4())}
    body = {"language": "ru", "text": _COMMENT}
    created = await client.post(_CONTENT, headers=headers, json=body)
    assert created.status_code == 201, created.text
    repeated = await client.post(_CONTENT, headers=headers, json=body)
    assert repeated.json()["id"] == created.json()["id"]
    review_url = f"{_CONTENT}/{created.json()['id']}/review"
    assert (await client.get(review_url)).json()["languages"]["ru"]["report"] is None

    await _tick(client, succeeded=1)
    review = (await client.get(review_url)).json()
    assert review["languages"]["ru"]["state"] == "passed"
    report = review["languages"]["ru"]["report"]
    assert report["findings"][0]["evidence_urls"] == [_EVIDENCE_URL]
    assert report["findings"][0]["citation_excerpt"] == _COMMENT
    snapshot = report["evidence"][0]
    assert snapshot["url"] == _EVIDENCE_URL
    assert snapshot["sha256"] == sha256(_EXCERPT.encode()).hexdigest()
    assert datetime.fromisoformat(snapshot["acquired_at"]) == checker.acquired_at
    approval = await client.post(
        review_url,
        headers=csrf(client),
        json={
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
            "decision": "accepted",
        },
    )
    assert approval.status_code == 200, approval.text
    await _tick(client, succeeded=0)
    await _request_own_release(client, created.json()["id"])
    await _tick(client, succeeded=4)
    ready = (await client.get(review_url)).json()
    assert set(ready["languages"]) == {"ru", "en", "sr-Latn"}
    assert {item["state"] for item in ready["languages"].values()} == {"passed"}
    assert ready["languages"]["ru"]["report"]["id"] == report["id"]
    assert {request.language.value for request in checker.checks} == {"ru", "en", "sr-Latn"}
    await _tick(client, succeeded=0)
    assert len(checker.checks) == 3


async def test_own_post_checks_original_only_on_request(
    fact_client: AsyncClient, checker: Checker
) -> None:
    created = await fact_client.post(
        _CONTENT,
        headers=csrf(fact_client),
        json={"language": "ru", "text": _COMMENT, "author_approved": True},
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    path = f"{_CONTENT}/{draft_id}"
    preview = f"/api/v1/approvals/{draft_id}"
    assert not (await fact_client.get(preview)).json()["texts_ready"]

    review = (await fact_client.get(path + "/review")).json()
    assert review["stage"] == "original" and review["original_decision"] is None
    await _tick(fact_client, succeeded=0)
    approved = await fact_client.post(
        path + "/review",
        headers=csrf(fact_client),
        json={
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
            "decision": "accepted",
        },
    )
    assert approved.status_code == 200, approved.text
    assert not (await fact_client.get(preview)).json()["texts_ready"]
    await _tick(fact_client, succeeded=0)
    assert not checker.checks
    chosen = await fact_client.put(
        path + "/release-languages",
        headers=csrf(fact_client),
        json={"version": created.json()["version"], "languages": ["ru"]},
    )
    assert chosen.status_code == 200, chosen.text
    assert (await fact_client.get(preview)).json()["texts_ready"]
    review = (await fact_client.get(path + "/review")).json()
    assert review["original_decision"]["decision"] == "accepted"
    assert review["decision"] is None

    for _ in range(2):
        requested = await fact_client.post(path + "/fact-check", headers=csrf(fact_client))
        assert requested.status_code == 202 and requested.json()["status"] == "queued"
    assert not (await fact_client.get(preview)).json()["texts_ready"]
    await _tick(fact_client, succeeded=1)
    assert [item.language.value for item in checker.checks] == ["ru"]
    ready = (await fact_client.get(preview)).json()
    assert ready["texts_ready"] and ready["languages"]["ru"]["review_state"] == "passed"
    assert ready["languages"]["ru"]["report_id"]
    assert ready["approval"] is None


async def test_external_check_skips_stale_revision_and_refuses_unfound_link(
    fact_client: AsyncClient, checker: Checker
) -> None:
    client = fact_client
    created = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={
            "url": "https://news.example.test/article",
            "language": "ru",
            "text": "Старый текст.",
        },
    )
    assert created.status_code == 201, created.text
    url = f"{_CONTENT}/{created.json()['id']}"
    updated = await client.patch(
        url, headers=csrf(client), json={"version": 1, "language": "ru", "text": _COMMENT}
    )
    assert updated.status_code == 200, updated.text
    checker.link = "https://impostor.example.test/evidence"
    await _tick(client, succeeded=1, failed=1)
    assert [item.text for item in checker.searches] == [_COMMENT]
    assert checker.checks[0].text == _COMMENT
    review = (await client.get(url + "/review")).json()
    assert review["languages"]["ru"]["report"] is None


@pytest.mark.parametrize("revoke_at", ["before", "retrieval", "check", "policy_change", "never"])
async def test_imported_post_uses_editor_text_and_rechecks_model_rights(
    fact_client: AsyncClient,
    checker: Checker,
    database_sessions: async_sessionmaker[AsyncSession],
    revoke_at: str,
) -> None:
    client = fact_client
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="rss",
                url="https://news.example.test/feed",
                external_id="news-feed",
                display_name="News Feed",
            ),
            principal=editor,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(
                access=SourceAccess.PUBLIC,
                permissions=frozenset({SourceOperation.STORE, SourceOperation.MODEL}),
            ),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    SourceImportEvent(
                        external_id="article",
                        revision="1",
                        url="https://news.example.test/article",
                        published_at=utc_now(),
                        text=_SOURCE_BODY,
                    ),
                ),
            ),
        )
        source_id = source.id
        source_policy = source.policy_version
    await _tick(client, succeeded=1)
    revision_id = imported.records[0].revision_id
    await accept_screened_candidate(client, database_sessions, revision_id, source_policy)
    created = await client.post(
        _CONTENT + "/from-source",
        headers=csrf(client),
        json={
            "language": "ru",
            "text": _COMMENT,
            "source_revision_id": str(imported.records[0].revision_id),
        },
    )
    assert created.status_code == 201, created.text

    async def change_rights() -> None:
        permissions = {SourceOperation.STORE}
        if revoke_at == "policy_change":
            permissions.update((SourceOperation.VIEW, SourceOperation.MODEL))
        async with database_sessions.begin() as session:
            await update_source(
                session,
                source_id,
                SourceUpdate(permissions=frozenset(permissions)),
                editor,
            )

    if revoke_at == "before":
        await change_rights()
    elif revoke_at in {"retrieval", "policy_change"}:
        checker.before_evidence = change_rights
    elif revoke_at == "check":
        checker.before_result = change_rights
    if revoke_at == "policy_change":
        await _tick(client, succeeded=0, failed=1)
    else:
        await _tick(client, succeeded=1)
    assert len(checker.searches) == (0 if revoke_at == "before" else 1)
    assert len(checker.checks) == (1 if revoke_at in {"check", "never"} else 0)
    for request in checker.searches + checker.checks:
        assert request.model_dump(mode="json") == {
            "language": "ru",
            "text": _COMMENT,
            "title": None,
            "schema_version": 2,
            "prompt_version": "v2",
        }
    url = f"{_CONTENT}/{created.json()['id']}/review"
    report = (await client.get(url)).json()["languages"]["ru"]["report"]
    assert (report is not None) == (revoke_at == "never")

    async with database_sessions() as session:
        actions = (
            await session.scalars(
                select(SecurityAudit.action).where(SecurityAudit.action.like("fact_check.%"))
            )
        ).all()
    assert actions.count("fact_check.evidence_admitted") == len(checker.searches)
    assert actions.count("fact_check.model_admitted") == len(checker.checks)


@pytest.mark.parametrize("has_findings", [True, False])
async def test_passed_requires_confirmed_evidence(
    fact_client: AsyncClient, checker: Checker, has_findings: bool
) -> None:
    checker.return_findings = has_findings
    checker.link = None
    created = await fact_client.post(
        _CONTENT, headers=csrf(fact_client), json={"language": "ru", "text": _COMMENT}
    )
    assert created.status_code == 201, created.text
    await _tick(fact_client, succeeded=1)
    review = (await fact_client.get(f"{_CONTENT}/{created.json()['id']}/review")).json()
    assert review["languages"]["ru"]["state"] == "warning"
    report = review["languages"]["ru"]["report"]
    assert report["evidence"] == []
    if has_findings:
        assert report["findings"][0]["verdict"] == "warning"
        assert report["findings"][0]["evidence_urls"] == []
        assert report["findings"][0]["citation_excerpt"] is None
    else:
        assert report["findings"] == []


async def test_expired_lease_blocks_second_fact_check_call(
    fact_client: AsyncClient,
    checker: Checker,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    created = await fact_client.post(
        _CONTENT, headers=csrf(fact_client), json={"language": "ru", "text": _COMMENT}
    )
    assert created.status_code == 201, created.text

    async def expire() -> None:
        async with database_sessions.begin() as session:
            job = await session.scalar(select(Job).where(Job.kind == FACT_CHECK_KIND))
            assert job is not None
            job.lease_expires_at = utc_now() - timedelta(seconds=1)

    checker.before_evidence = expire
    result = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(checker)}, max_jobs=1
    )
    assert result.lost_lease == 1
    assert len(checker.searches) == 1
    assert not checker.checks
    review = (await fact_client.get(f"{_CONTENT}/{created.json()['id']}/review")).json()
    assert review["languages"]["ru"]["report"] is None


async def test_news_fact_check_requires_an_editor_request_and_current_source_permission(
    fact_client: AsyncClient,
    checker: Checker,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = fact_client
    editor = await editor_principal(client, database_sessions)
    changelog = "https://github.com/aelev/example/blob/main/CHANGELOG.md"
    model_permissions = frozenset({SourceOperation.STORE, SourceOperation.MODEL})
    reads: list[SourceSnapshot] = []

    async def read_changelog(
        source: SourceSnapshot, *, sessions: async_sessionmaker[AsyncSession]
    ) -> SourceBatch:
        reads.append(source)
        return SourceBatch((), "same-commit", advance_cursor=True, initial_complete=True)

    monkeypatch.setattr("aelev_media_engine.source_sync._read_public_source", read_changelog)
    async with database_sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                kind=SourceKind.DEVELOPMENT,
                adapter="github",
                url=changelog,
                display_name="AELEV Example",
                external_id="106",
            ),
            principal=editor,
        )
        source_id = source.id
        await update_source(
            session,
            source_id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=model_permissions),
            editor,
        )
        await set_source_enabled(session, source_id, True, editor, kind=SourceKind.DEVELOPMENT)
        observed = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source_id,
                records=(
                    SourceImportEvent(
                        external_id="latest-release",
                        revision="v1",
                        url=changelog.replace("/main/", f"/{'a' * 40}/") + "#L5-L8",
                        published_at=utc_now(),
                        text="Исходная строка ченджлога.",
                    ),
                ),
            ),
        )

    await _tick(client, succeeded=1)
    text = "Пользователь получает рассчитанные значения."
    created = await client.post(
        f"{_CONTENT}/from-source",
        headers=csrf(client),
        json={
            "language": "ru",
            "text": text,
            "reader_impact": text,
            "source_revision_id": str(observed.records[0].revision_id),
        },
    )
    assert created.status_code == 201, created.text
    draft_url = f"{_CONTENT}/{created.json()['id']}"
    check_url = draft_url + "/fact-check"
    review_url = draft_url + "/review"
    await _tick(client, succeeded=0)
    assert checker.searches == []
    assert (await client.get(review_url)).json()["languages"]["ru"]["state"] == "optional"

    assert (await client.post(check_url)).status_code == 403
    async with database_sessions.begin() as session:
        await update_source(
            session,
            source_id,
            SourceUpdate(permissions=frozenset({SourceOperation.STORE})),
            editor,
        )
    rejected = await client.post(check_url, headers=csrf(client))
    assert rejected.status_code == 409
    await _tick(client, succeeded=0)

    async with database_sessions.begin() as session:
        await update_source(session, source_id, SourceUpdate(permissions=model_permissions), editor)
    for _ in range(2):
        requested = await client.post(check_url, headers=csrf(client))
        assert requested.status_code == 202 and requested.json()["status"] == "queued"
        assert requested.headers["Location"] == review_url

    await _tick(client, succeeded=2)
    [read] = reads
    assert read.id == source_id and read.cursor is None and read.may_store
    assert [request.text for request in checker.searches] == [text]
    assert [request.text for request in checker.checks] == [text]
    reviewed = (await client.get(review_url)).json()["languages"]["ru"]
    assert reviewed["report"]["verdict"] == "passed"
    assert reviewed["report"]["evidence"][0]["url"] == _EVIDENCE_URL
    completed = await client.post(check_url, headers=csrf(client))
    assert completed.status_code == 202 and completed.json()["status"] == "completed"
    await _tick(client, succeeded=0)
