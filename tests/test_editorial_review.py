import json
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal, run_cli
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import _editorial_token
from test_editorial_api import editorial_client as editorial_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.language_tags import LEGACY_LANGUAGES
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review import current_translation_approval, record_fact_check
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    FactCheckFinding,
)
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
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
    SOURCE_REVISION_KIND,
    import_source_batch,
    prepare_source_revision,
    register_source,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_TRANSLATIONS = {"en": "Research update.", "sr-Latn": "Novosti iz istraživanja."}
_OFFICIAL_URL = "https://www.sec.gov/edgar/search/"


async def _login_owner(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)


async def _translate(client: AsyncClient, draft: dict[str, Any]) -> None:
    url = f"{_CONTENT}/{draft['id']}"
    version = draft["version"]
    for language, text in _TRANSLATIONS.items():
        feedback = await client.patch(
            url,
            headers=csrf(client),
            json={"version": version, "language": language, "text": text},
        )
        assert feedback.status_code == 200, feedback.text
        version = feedback.json()["version"]


async def _record(
    sessions: async_sessionmaker[AsyncSession],
    review: dict[str, Any],
    language: str,
    verdict: CheckVerdict,
    *,
    with_evidence: bool = True,
) -> str:
    finding = FactCheckFinding(
        assertion="Утверждение о доступности опубликованного отчёта.",
        verdict=verdict,
        note="Результат проверки контролируемого примера.",
        evidence_urls=[_OFFICIAL_URL],
    )
    revision_id = review["languages"][language]["revision_id"]
    async with sessions.begin() as session:
        report = await record_fact_check(
            session,
            draft_id=UUID(review["draft_id"]),
            revision_id=UUID(revision_id),
            verdict=verdict,
            findings=[finding],
            evidence=(
                [{"url": _OFFICIAL_URL, "acquired_at": utc_now().isoformat(), "sha256": "0" * 64}]
                if with_evidence
                else []
            ),
        )
        return str(report.id)


async def test_fact_check_presentation_excludes_original_article_from_legacy_report(
    editorial_client: AsyncClient, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client = editorial_client
    await _login_owner(client)
    article = "https://research.example.test/article"
    created = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "text": "В статье описан публичный отчёт.",
            "url": "https://t.me/research/1",
            "article_url": article,
            "material_language": "ru",
        },
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    url = f"{_CONTENT}/{draft_id}/review"
    revision = (await client.get(url)).json()["languages"]["ru"]["revision_id"]
    async with database_sessions.begin() as session:
        await record_fact_check(
            session,
            draft_id=UUID(draft_id),
            revision_id=UUID(revision),
            verdict=CheckVerdict.PASSED,
            findings=[
                {
                    "assertion": "В статье описан публичный отчёт.",
                    "verdict": CheckVerdict.PASSED,
                    "note": "Это подтверждает сама статья.",
                    "evidence_urls": [article],
                },
                {
                    "assertion": "Отчёт есть в реестре.",
                    "verdict": CheckVerdict.PASSED,
                    "note": "В реестре есть запись об отчёте.",
                    "evidence_urls": [_OFFICIAL_URL],
                },
            ],
            evidence=[
                {"url": link, "acquired_at": utc_now().isoformat(), "sha256": "0" * 64}
                for link in (article, _OFFICIAL_URL)
            ],
        )
    review = (await client.get(url)).json()["languages"]["ru"]
    assert review["report"]["findings"][0]["evidence_urls"] == [article]
    presentation = review["report"]["presentation"]
    assert presentation["verdict"] == "warning"
    first, second = presentation["findings"]
    assert first["verdict"] == "warning" and first["evidence_urls"] == []
    assert "независимый официальный источник" in first["note"]
    assert second["verdict"] == "passed" and second["evidence_urls"] == [_OFFICIAL_URL]


def _input(review: dict[str, Any], decision: str = "accepted", **fields: Any) -> dict[str, Any]:
    return {
        "expected_version": review["version"],
        "expected_review_token": review["review_token"],
        "decision": decision,
        **fields,
    }


async def _accept_original(
    client: AsyncClient, url: str, preview: dict[str, Any], **fields: Any
) -> dict[str, Any]:
    assert preview["stage"] == "original"
    response = await client.post(url, headers=csrf(client), json=_input(preview, **fields))
    assert response.status_code == 200, response.text
    snapshot: dict[str, Any] = response.json()
    assert snapshot["stage"] == "localized"
    assert snapshot["original_decision"]["decision"] == "accepted"
    assert snapshot["decision"] is None
    return snapshot


async def _translation_allowed(
    sessions: async_sessionmaker[AsyncSession], draft_id: str, approval_id: str
) -> bool:
    async with sessions.begin() as session:
        draft = await session.get(Draft, UUID(draft_id), with_for_update={"read": True})
        assert draft is not None
        return await current_translation_approval(session, draft, UUID(approval_id))


@pytest.mark.parametrize("kind", ["own", "external"])
async def test_required_reviews_check_each_current_language(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = editorial_client
    await _login_owner(client)
    material = {"language": "ru", "text": "Новости исследования."}
    original_date = utc_now()
    path = _CONTENT
    if kind == "external":
        path += "/external"
        material["material_language"] = "en"
        material["url"] = "https://research.example.test/new"
        material["published_at"] = original_date.isoformat()
    created = await client.post(path, headers=csrf(client), json=material)
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}/review"

    response = await client.get(url)
    assert response.status_code == 200, response.text
    initial = response.json()
    assert initial["draft_id"] == draft["id"] and initial["version"] == 1
    assert initial["stage"] == "original"
    assert initial["original_decision"] is None and initial["decision"] is None
    assert initial["languages"]["ru"]["text"] == material["text"]
    assert initial["languages"]["en"]["text"] is None
    assert {language: item["state"] for language, item in initial["languages"].items()} == {
        "ru": "pending",
        "en": "missing",
        "sr-Latn": "missing",
    }
    assert (await client.post(url, headers=csrf(client), json=_input(initial))).status_code == 409

    await _record(database_sessions, initial, "ru", CheckVerdict.PASSED)
    original = (await client.get(url)).json()
    assert (await client.post(url, headers=csrf(client), json=_input(initial))).status_code == 409
    approval = await _accept_original(client, url, original)
    approval_id = approval["original_decision"]["id"]
    assert await _translation_allowed(database_sessions, draft["id"], approval_id)
    assert (await client.post(url, headers=csrf(client), json=_input(original))).status_code == 409
    assert (await client.post(url, headers=csrf(client), json=_input(approval))).status_code == 409
    await _translate(client, draft)
    translations = (await client.get(url)).json()
    assert translations["stage"] == "localized"
    assert translations["original_decision"]["id"] == approval_id
    assert await _translation_allowed(database_sessions, draft["id"], approval_id)
    assert translations["languages"]["ru"]["state"] == "passed"
    for language, text in _TRANSLATIONS.items():
        assert translations["languages"][language]["state"] == "pending"
        assert translations["languages"][language]["text"] == text
    await _record(database_sessions, translations, "en", CheckVerdict.PASSED)
    failed_id = await _record(database_sessions, translations, "sr-Latn", CheckVerdict.FAILED)
    failed = (await client.get(url)).json()
    assert failed["languages"]["sr-Latn"]["state"] == "failed"
    assert failed["languages"]["sr-Latn"]["report"]["id"] == failed_id
    assert (await client.post(url, headers=csrf(client), json=_input(failed))).status_code == 409

    warning_id = await _record(database_sessions, translations, "sr-Latn", CheckVerdict.WARNING)
    warning = (await client.get(url)).json()
    assert warning["version"] == failed["version"]
    assert warning["review_token"] != failed["review_token"]
    assert warning["languages"]["sr-Latn"]["state"] == "warning"
    report = warning["languages"]["sr-Latn"]["report"]
    assert report["id"] == warning_id and report["verdict"] == "warning"
    assert report["findings"][0]["evidence_urls"] == [_OFFICIAL_URL]
    stale = await client.post(
        url, headers=csrf(client), json=_input(failed, reason="Данные подтверждены редактором.")
    )
    assert stale.status_code == 409, stale.text
    assert (await client.post(url, headers=csrf(client), json=_input(warning))).status_code == 409
    malformed = _input(warning, findings=[], reason="Попытка подменить отчёт.")
    assert (await client.post(url, headers=csrf(client), json=malformed)).status_code == 422
    if kind == "external":
        with monkeypatch.context() as clock:
            clock.setattr(
                "aelev_media_engine.editorial.review.utc_now",
                lambda: original_date + timedelta(days=14),
            )
            expired = await client.post(
                url, headers=csrf(client), json=_input(warning, reason="Данные сверены.")
            )
        assert expired.status_code == 409
        assert expired.json()["detail"] == "Срок актуальности внешнего материала истёк"
    accepted = await client.post(
        url, headers=csrf(client), json=_input(warning, reason="Источник сверен редактором.")
    )
    assert accepted.status_code == 200, accepted.text
    accepted_view = accepted.json()
    assert accepted_view["decision"]["decision"] == "accepted"
    assert accepted_view["decision"]["reason"] == "Источник сверен редактором."
    assert accepted_view["review_token"] != warning["review_token"]
    stale = await client.post(
        url, headers=csrf(client), json=_input(warning, "rejected", reason="Есть замечание.")
    )
    assert stale.status_code == 409, stale.text

    await _record(database_sessions, translations, "sr-Latn", CheckVerdict.PASSED)
    updated = (await client.get(url)).json()
    assert updated["version"] == accepted_view["version"]
    assert updated["review_token"] != accepted_view["review_token"]
    assert updated["decision"] is None
    assert updated["original_decision"]["id"] == approval_id
    assert updated["languages"]["sr-Latn"]["state"] == "passed"
    assert (
        await client.post(url, headers=csrf(client), json=_input(updated, "rejected"))
    ).status_code == 409
    rejected = await client.post(
        url, headers=csrf(client), json=_input(updated, "rejected", reason="Требуется правка.")
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["decision"]["decision"] == "rejected"
    assert not await _translation_allowed(database_sessions, draft["id"], approval_id)

    await _record(database_sessions, translations, "ru", CheckVerdict.WARNING)
    new_original = (await client.get(url)).json()
    assert new_original["stage"] == "original"
    assert new_original["original_decision"] is None and new_original["decision"] is None
    assert (
        await client.post(url, headers=csrf(client), json=_input(new_original))
    ).status_code == 409
    refreshed = await _accept_original(
        client, url, new_original, reason="Сверено после новой проверки."
    )
    refreshed_id = refreshed["original_decision"]["id"]
    assert refreshed_id != approval_id
    assert not await _translation_allowed(database_sessions, draft["id"], approval_id)
    assert await _translation_allowed(database_sessions, draft["id"], refreshed_id)

    changed = await client.patch(
        f"{_CONTENT}/{draft['id']}",
        headers=csrf(client),
        json={"version": refreshed["version"], "language": "ru", "text": "Обновлённый текст."},
    )
    assert changed.status_code == 200, changed.text
    after_edit = (await client.get(url)).json()
    assert after_edit["stage"] == "original"
    assert after_edit["original_decision"] is None and after_edit["decision"] is None
    assert not await _translation_allowed(database_sessions, draft["id"], refreshed_id)
    assert {language: item["state"] for language, item in after_edit["languages"].items()} == {
        "ru": "pending",
        "en": "stale",
        "sr-Latn": "stale",
    }
    assert (
        await client.post(url, headers=csrf(client), json=_input(after_edit))
    ).status_code == 409


async def test_draft_review_respects_browser_and_writer_permissions(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    missing_url = f"{_CONTENT}/{uuid4()}/review"
    assert (await client.get(missing_url)).status_code == 401
    await _login_owner(client)
    assert (await client.get(missing_url)).status_code == 404
    author = await _editorial_token(client, "review-writer")
    other = await _editorial_token(client, "other-review-writer")
    draft = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Исследование."}
    )
    assert draft.status_code == 201, draft.text
    review_url = f"{_CONTENT}/{draft.json()['id']}/review"
    own_review = await client.get(review_url, headers=author)
    assert own_review.status_code == 200, own_review.text
    rejection = _input(own_review.json(), "rejected", reason="Нужна редактура.")
    assert (await client.get(review_url, headers=other)).status_code == 200
    assert (await client.post(review_url, headers=author, json=rejection)).status_code == 403
    assert (await client.post(review_url, headers=other, json=rejection)).status_code == 403
    assert (await client.post(review_url, json=rejection)).status_code == 403
    result = await client.post(review_url, headers=csrf(client), json=rejection)
    assert result.status_code == 200, result.text


async def test_development_original_approval_allows_translation_without_fact_check(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client = editorial_client
    await _login_owner(client)
    editor = await editor_principal(client, database_sessions)
    changelog = "https://github.com/aelev/example/blob/main/CHANGELOG.md"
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
        await update_source(
            session,
            source.id,
            SourceUpdate(
                access=SourceAccess.PUBLIC,
                permissions=frozenset({SourceOperation.STORE, SourceOperation.VIEW}),
            ),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.DEVELOPMENT)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    SourceImportEvent(
                        external_id="latest-release",
                        revision="v1",
                        url=changelog.replace("/main/", f"/{'a' * 40}/") + "#L5-L8",
                        published_at=utc_now(),
                    ),
                ),
            ),
        )
    assert (
        await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    ).succeeded == 1
    created = await client.post(
        _CONTENT + "/from-source",
        headers=csrf(client),
        json={
            "language": "ru",
            "text": "Стали доступны уточнения.",
            "reader_impact": "Пользователь получает рассчитанные значения.",
            "source_revision_id": str(imported.records[0].revision_id),
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}/review"
    initial = (await client.get(url)).json()
    assert initial["languages"]["ru"]["state"] == "optional"
    approval = await _accept_original(client, url, initial)
    assert (await client.post(url, headers=csrf(client), json=_input(approval))).status_code == 409
    await _translate(client, draft)
    translated = (await client.get(url)).json()
    assert {item["state"] for item in translated["languages"].values()} == {"optional"}
    accepted = await client.post(url, headers=csrf(client), json=_input(translated))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["decision"]["decision"] == "accepted"
    async with database_sessions() as session:
        fact_checks = await session.scalar(select(Job.id).where(Job.kind == FACT_CHECK_KIND))
        assert fact_checks is None


async def test_existing_exact_localized_decision_remains_current(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
) -> None:
    client = editorial_client
    await _login_owner(client)
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Материал."}
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    await _translate(client, draft)

    url = f"{_CONTENT}/{draft['id']}/review"
    preview = (await client.get(url)).json()
    report_ids = [
        await _record(
            database_sessions, preview, language.value, CheckVerdict.PASSED, with_evidence=False
        )
        for language in LEGACY_LANGUAGES
    ]
    editor = await editor_principal(client, database_sessions)
    legacy_id = uuid4()
    run_cli(migrated_schema, "alembic", "downgrade", "0009_editorial_translation")
    async with database_sessions.begin() as session:
        await session.execute(
            sql_text(
                """
                INSERT INTO editorial_reviews (
                    id, draft_id, editor_id, draft_version, decision,
                    revision_ids, report_ids, created_at
                ) VALUES (
                    :id, :draft_id, :editor_id, :draft_version, 'accepted',
                    CAST(:revision_ids AS jsonb), CAST(:report_ids AS jsonb), :created_at
                )
                """
            ),
            {
                "id": legacy_id,
                "draft_id": UUID(draft["id"]),
                "editor_id": editor.actor_id,
                "draft_version": preview["version"],
                "revision_ids": json.dumps(
                    [
                        preview["languages"][language.value]["revision_id"]
                        for language in LEGACY_LANGUAGES
                    ]
                ),
                "report_ids": json.dumps(report_ids),
                "created_at": utc_now(),
            },
        )
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    run_cli(migrated_schema, "alembic", "check")

    preserved = (await client.get(url)).json()
    assert preserved["stage"] == "localized"
    assert preserved["original_decision"] is None
    assert preserved["decision"]["id"] == str(legacy_id)
    assert preserved["decision"]["decision"] == "accepted"
    assert not await _translation_allowed(database_sessions, draft["id"], str(legacy_id))
