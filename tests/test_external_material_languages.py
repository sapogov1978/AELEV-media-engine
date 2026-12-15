from datetime import datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import run_cli
from httpx import AsyncClient
from sqlalchemy import select
from test_development_release import _dispatch_due_publications
from test_editorial_fact_check import _EVIDENCE_URL, Checker
from test_editorial_translation import _accept_original
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _accept_localized,
    _approve_texts,
    _choose,
    _confirm,
    _platform,
    _qualify_fixture_routes,
    _register,
    _release_photo,
)
from test_publication_targets import editorial_client as editorial_client
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.config import Settings
from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.fact_check import build_fact_check_handler
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.media_plan import book_day_slots
from aelev_media_engine.publication.models import PublicationDaySlot
from aelev_media_engine.worker import run_batch

_CONTENT = "/api/v1/content"


@pytest.mark.postgres
async def test_external_languages_and_platforms_saved_together(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = _platform("Редакция", "editorial")
    for account in platform["destinations"]:
        if account["language"] != "en":
            account.update(enabled=False, url=None)
    await _register(client, platform)
    created = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": "https://publisher.test/article",
            "language": "ru",
            "text": "Рекомендация редакции.",
            "published_at": utc_now().isoformat(),
            "material_language": "en",
            "release_languages": ["ru"],
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    path = f"/api/v1/approvals/{draft['id']}/destinations"
    payload = {
        "expected_version": 0,
        "platform_names": ["Редакция"],
        "release_languages": {"version": draft["version"], "languages": ["en"]},
    }
    rejected = await client.put(
        path, headers=csrf(client), json=payload | {"platform_names": ["Неизвестная"]}
    )
    assert rejected.status_code == 409, rejected.text
    assert (await client.get(f"{_CONTENT}/{draft['id']}")).json()["release_languages"] == ["ru"]
    saved = await client.put(path, headers=csrf(client), json=payload)
    assert saved.status_code == 200, saved.text
    preview = saved.json()
    assert preview["selected_platform_names"] == ["Редакция"]
    assert preview["release_languages"] == ["en"]
    assert [target["language"] for target in preview["targets"]] == ["en"]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("language", "selected", "expected"),
    [
        ("ru", None, {"ru"}),
        ("sr", None, {"sr-Latn"}),
        ("en", None, {"en", "ru", "sr-Latn"}),
        ("en", ["en"], {"en"}),
    ],
)
async def test_external_article_limits_translations_and_destinations(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    language: str,
    selected: list[str] | None,
    expected: set[str],
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакция", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
    result = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": "https://publisher.test/article",
            "language": "ru",
            "text": "Рекомендация редакции.",
            "published_at": utc_now().isoformat(),
            "material_language": language,
            "release_languages": selected,
        },
    )
    assert result.status_code == 201, result.text
    draft = result.json()
    assert set(draft["release_languages"]) == expected
    await _approve_texts(client, database_sessions, draft["id"])
    async with database_sessions() as session:
        jobs = await session.scalars(select(Job).where(Job.kind == TRANSLATION_KIND))
        assert {job.payload["target_language"] for job in jobs} == expected - {"ru"}
    preview = await _choose(client, draft["id"], 0, [platform["name"]])
    assert {target["language"] for target in preview["targets"]} == expected
    assert preview["blocker"] is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    "include_fact_citations", [None, False], ids=["default", "without-citations"]
)
async def test_approved_russian_article_waits_and_releases_only_to_russian_destination(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    include_fact_citations: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    original = "https://t.me/marketresearch/21"
    article = "https://publisher.test/research-ru"
    claim = "Отчёт раскрывает методику."
    suffix = "Её стоит обсудить. Ссылка редакции https://editorial.test/context"
    comment = f"{claim} {suffix}"
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": original,
            "article_url": article,
            "language": "ru",
            "material_language": "ru",
            "text": comment,
            "published_at": utc_now().isoformat(),
        },
    )
    assert response.status_code == 201, response.text
    draft_id = response.json()["id"]
    await _release_photo(client, database_sessions, draft_id)
    checker = Checker()
    checker.citation_excerpt = claim
    checked = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(checker)}
    )
    assert checked.succeeded == 1
    draft_path = f"{_CONTENT}/{draft_id}"
    review = (await client.get(f"{draft_path}/review")).json()
    assert review["include_fact_citations"] is True
    cited_text = f"{claim} ({_EVIDENCE_URL}) {suffix}"
    assert review["languages"]["ru"]["text"] == comment
    assert review["languages"]["ru"]["text_with_fact_citations"] == cited_text
    choice = (
        {} if include_fact_citations is None else {"include_fact_citations": include_fact_citations}
    )
    original_review = await client.post(
        f"{draft_path}/review",
        headers=csrf(client),
        json={
            "decision": "accepted",
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
            **choice,
        },
    )
    assert original_review.status_code == 200, original_review.text
    approval_path = f"/api/v1/approvals/{draft_id}"
    schedule_path = f"/api/v1/distribution/{draft_id}/schedule"
    with_links = include_fact_citations is not False
    expected_text = cited_text if with_links else comment
    original_snapshot = original_review.json()
    assert original_snapshot["original_decision"]["include_fact_citations"] is with_links
    original_preview = (await client.get(approval_path)).json()
    assert original_preview["include_fact_citations"] is with_links
    assert original_preview["languages"]["ru"]["text"] == expected_text
    localized = await _accept_localized(client, draft_path)
    assert localized["decision"]["include_fact_citations"] is with_links
    assert localized["languages"]["ru"]["text"] == comment
    assert localized["languages"]["ru"]["text_with_fact_citations"] == cited_text
    assert localized["languages"]["ru"]["report"]["findings"][0]["evidence_urls"] == [_EVIDENCE_URL]
    empty = (await client.get(approval_path)).json()
    assert empty["blocker"] == "choose_destinations"
    assert empty["languages"]["ru"]["text"] == expected_text
    if not with_links:
        for enabled, body in ((True, cited_text), (False, comment)):
            changed = await client.post(
                f"{draft_path}/review",
                headers=csrf(client),
                json={
                    "decision": "accepted",
                    "expected_version": localized["version"],
                    "expected_review_token": localized["review_token"],
                    "include_fact_citations": enabled,
                },
            )
            assert changed.status_code == 200, changed.text
            localized = changed.json()
            next_preview = (await client.get(approval_path)).json()
            assert next_preview["include_fact_citations"] is enabled
            assert next_preview["languages"]["ru"]["text"] == body
            stale = await client.post(
                approval_path,
                headers=csrf(client),
                json={"expected_preview_token": empty["preview_token"]},
            )
            assert stale.status_code == 409, stale.text
            empty = next_preview
    waiting = await _confirm(client, draft_id, empty["preview_token"])
    assert waiting["current"] and waiting["targets"] == []
    assert (await client.get(schedule_path)).json()["approval_id"] == waiting["id"]
    if with_links:
        run_cli(migrated_schema, "alembic", "downgrade", "0039_editorial_bot_input")
        run_cli(migrated_schema, "alembic", "upgrade", "head")
        migrated = (await client.get(approval_path)).json()
        assert migrated["preview_token"] == empty["preview_token"]
        assert migrated["approval"]["id"] == waiting["id"] and migrated["approval"]["current"]
    else:
        with pytest.raises(AssertionError, match="Откат удалит решение"):
            run_cli(migrated_schema, "alembic", "downgrade", "0039_editorial_bot_input")

        def fits(
            _publisher: PublicationFixturePublisher, request: AutomaticDeliveryRequest
        ) -> bool:
            return len(request.text) <= len(comment)

        monkeypatch.setattr(PublicationFixturePublisher, "supports_content", fits)

    platform = await _register(client, _platform("Редакция", "editorial"))
    routes = await _qualify_fixture_routes(database_sessions, platform)
    destination_ids = {item["language"]: item["id"] for item in platform["destinations"]}
    english_id = destination_ids["en"]
    rejected = await client.put(
        f"{approval_path}/destinations",
        headers=csrf(client),
        json={
            "expected_version": 0,
            "platform_names": [platform["name"]],
            "automatic_routes": {english_id: str(routes[english_id])},
        },
    )
    assert rejected.status_code == 409, rejected.text
    selected = await _choose(client, draft_id, 0, [platform["name"]])
    assert selected["blocker"] is None
    [target] = selected["approval"]["targets"]
    assert target["language"] == "ru" and target["destination_id"] == destination_ids["ru"]
    assert selected["source"] == {"url": article, "attribution": "link"}
    assert selected["approval"]["review_id"] == waiting["review_id"]

    publisher = PublicationFixturePublisher()
    zone = ZoneInfo("Europe/Belgrade")
    day = utc_now().astimezone(zone).date() + timedelta(days=1)
    async with database_sessions.begin() as session:
        await book_day_slots(
            session,
            datetime.combine(day, time(7), zone),
            {PUBLICATION_FIXTURE_KEY},
            {PUBLICATION_FIXTURE_KEY: publisher},
        )
        slot = await session.get_one(
            PublicationDaySlot, (UUID(platform["id"]), day, UUID(draft_id))
        )
        scheduled_at = slot.slot_at
    monkeypatch.setattr(automatic_worker, "utc_now", lambda: scheduled_at)
    await _dispatch_due_publications(database_sessions, publisher, scheduled_at)
    [sent] = publisher.sent
    assert sent.language.value == "ru" and str(sent.destination_id) == destination_ids["ru"]
    assert sent.text == expected_text
    assert sent.source_url == article and sent.source_attribution == "link"
    async with database_sessions() as session:
        [attempt] = list(await session.scalars(select(AutomaticDeliveryAttempt)))
        assert attempt.request_snapshot["text"] == expected_text
        assert attempt.request_snapshot["source_url"] == article
    retained = (await client.get(f"{_CONTENT}/{draft_id}")).json()
    assert retained["source_url"] == original and retained["article_url"] == article
    assert retained["revisions"][0]["text"] == comment


async def test_ambiguous_telegram_post_waits_for_article_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(url: str) -> str:
        assert url == "https://t.me/marketresearch/21?embed=1"
        return (
            '<div data-post="marketresearch/21"><div class="tgme_widget_message_text">'
            "Эти публикации предлагают разные подходы к анализу рыночных данных. "
            '<a href="https://publisher.test/report">Отчёт</a>'
            '<a href="https://publisher.test/article">Статья</a></div></div>'
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    assert await material_probe.inspect_material("https://t.me/s/marketresearch/21") == (None, None)


@pytest.mark.postgres
async def test_unknown_language_requires_editor_input(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={"url": "https://publisher.test/unknown", "language": "ru", "text": "Комментарий."},
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    path = f"{_CONTENT}/{draft['id']}"
    approval_path = f"/api/v1/approvals/{draft['id']}"
    preview = (await client.get(approval_path)).json()
    assert preview["blocker"] == "material_language_required"
    assert preview["available_platform_names"] == []
    approval = await client.post(
        approval_path,
        headers=csrf(client),
        json={"expected_preview_token": preview["preview_token"]},
    )
    assert approval.status_code == 409 and "язык внешнего материала" in approval.json()["detail"]
    review = (await client.get(f"{path}/review")).json()
    blocked = await client.post(
        f"{path}/review",
        headers=csrf(client),
        json={
            "decision": "accepted",
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
        },
    )
    assert blocked.status_code == 409
    assert "язык внешнего материала" in blocked.json()["detail"]
    updated = await client.put(
        f"{path}/material",
        headers=csrf(client),
        json={"version": draft["version"], "material_language": "ru"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["release_languages"] == ["ru"]
    assert updated.json()["revisions"][0]["id"] != draft["revisions"][0]["id"]
    incompatible = await client.put(
        f"{path}/material",
        headers=csrf(client),
        json={
            "version": updated.json()["version"],
            "material_language": "ru",
            "release_languages": ["en"],
        },
    )
    assert incompatible.status_code == 409, incompatible.text


@pytest.mark.postgres
async def test_source_details_finds_article_under_read_link_without_changing_draft(
    editorial_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = "https://t.me/marketresearch/25"
    article = "https://publisher.test/articles/stream?utm_source=telegram&utm_medium=post"
    available = False
    prose = "Автор объясняет, как сохранить состояние рынка и воспроизвести его при проверке. "

    async def fetch(url: str) -> str | None:
        if not available:
            return None
        if url == f"{original}?embed=1":
            return (
                '<div data-post="marketresearch/25"><div class="tgme_widget_message_text">'
                f'<a href="{article.replace("&", "&amp;amp;")}">читай</a> '
                '<a href="https://publisher.test/articles/related">Недавняя публикация</a>'
                "</div></div>"
            )
        assert url == article
        return (
            '<html lang="ru"><title>Как сохранить и воспроизвести поток рыночных данных</title>'
            f"<article>{prose * 30}"
            + "This code example shows how to process and serialize a stream. " * 180
            + "</article></html>"
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={"url": original, "language": "ru", "text": "Комментарий редактора."},
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    assert draft["article_url"] is None and draft["material_language"] is None
    available = True
    path = f"{_CONTENT}/{draft['id']}"
    inspected = await client.get(f"{path}/source-details")
    assert inspected.status_code == 200, inspected.text
    assert inspected.json() == {"article_url": article, "material_language": "ru"}
    assert (await client.get(path)).json() == draft


@pytest.mark.postgres
async def test_own_language_selection_preserves_original_without_requesting_translation(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Текст редактора."}
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    path = f"{_CONTENT}/{draft['id']}"
    assert set(draft["available_release_languages"]) == {"ru", "en", "sr-Latn"}
    reduced = await client.put(
        f"{path}/release-languages",
        headers=csrf(client),
        json={"version": draft["version"], "languages": ["ru"]},
    )
    assert reduced.status_code == 200, reduced.text
    assert reduced.json()["release_languages"] == ["ru"]
    await _accept_original(client, database_sessions, path)
    snapshot = (await client.get(f"{path}/review")).json()
    assert snapshot["original_decision"] is not None
    updated = await client.put(
        f"{path}/release-languages",
        headers=csrf(client),
        json={"version": snapshot["version"], "languages": ["ru", "en"]},
    )
    assert updated.status_code == 200, updated.text
    assert set(updated.json()["release_languages"]) == {"ru", "en"}
    assert updated.json()["revisions"] == draft["revisions"]
    review = (await client.get(f"{path}/review")).json()
    assert review["original_decision"] == snapshot["original_decision"]
    async with database_sessions() as session:
        jobs = await session.scalars(select(Job).where(Job.kind == TRANSLATION_KIND))
        assert list(jobs) == []


@pytest.mark.postgres
async def test_editor_can_approve_single_language_or_archive_before_publication(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    from test_editorial_translation import _record_passed

    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for choice in ("accepted", "rejected"):
        created = await client.post(
            _CONTENT,
            headers=csrf(client),
            json={"language": "ru", "text": "Комментарий редактора."},
        )
        assert created.status_code == 201, created.text
        draft = created.json()
        path = f"{_CONTENT}/{draft['id']}"
        reduced = await client.put(
            f"{path}/release-languages",
            headers=csrf(client),
            json={"version": draft["version"], "languages": ["ru"]},
        )
        assert reduced.status_code == 200, reduced.text
        await _record_passed(
            database_sessions, UUID(draft["id"]), UUID(draft["revisions"][0]["id"])
        )
        snapshot = (await client.get(f"{path}/review")).json()
        decision = await client.post(
            f"{path}/review",
            headers=csrf(client),
            json={
                "expected_version": snapshot["version"],
                "expected_review_token": snapshot["review_token"],
                "decision": choice,
                "include_fact_citations": False,
                "approve_single_language": True,
                "archive": choice == "rejected",
            },
        )
        assert decision.status_code == 200, decision.text
        if choice == "accepted":
            assert decision.json()["decision"]["decision"] == "accepted"
            assert decision.json()["include_fact_citations"] is False
            preview = (await client.get(f"/api/v1/approvals/{draft['id']}")).json()
            assert preview["approval"] is None
        else:
            [archived] = (await client.get(_CONTENT, params={"archived": True})).json()
            assert archived["id"] == draft["id"] and archived["archived_at"]
            active = (await client.get(_CONTENT)).json()
            assert draft["id"] not in {item["id"] for item in active}
            stored = (await client.get(path)).json()
            assert stored["archived_at"] and stored["can_edit"] is False
            edit = await client.patch(
                path,
                headers=csrf(client),
                json={
                    "version": stored["version"],
                    "language": "ru",
                    "text": "Правка.",
                },
            )
            assert edit.status_code == 409, edit.text


@pytest.mark.postgres
async def test_english_article_in_russian_telegram_post_uses_direct_link(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = "https://t.me/marketresearch/21"
    article = "https://publisher.test/research"

    async def fetch(url: str) -> str | None:
        if url == original + "?embed=1":
            return (
                '<div data-post="marketresearch/20"><div class="tgme_widget_message_text">'
                '<a href="https://publisher.test/other">Другая запись</a></div></div>'
                '<div data-post="marketresearch/21"><div class="tgme_widget_message_text">'
                f'<a href="{article}">Статья об исследовании рынка</a></div></div>'
            )
        assert url == article
        return (
            '<html lang="ru"><nav>'
            + "Вход в личный кабинет, домашняя страница, правила использования. " * 10
            + "</nav><article>This article compares two experiments. "
            "The researchers explain how to validate results using independent data."
            "</article></html>"
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": original,
            "language": "ru",
            "text": "Сравнение пригодится исследователям.",
            "release_languages": ["en"],
        },
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    assert draft["source_url"] == original and draft["article_url"] == article
    assert draft["material_language"] == "en"
    path = f"{_CONTENT}/{draft['id']}"
    await _accept_original(client, database_sessions, path)
    preview = await client.get(f"/api/v1/approvals/{draft['id']}")
    assert preview.json()["source"]["url"] == article
    async with database_sessions() as session:
        jobs = await session.scalars(select(Job).where(Job.kind == TRANSLATION_KIND))
        [job] = list(jobs)
        assert job.payload["draft_id"] == str(UUID(draft["id"]))
        assert job.payload["target_language"] == "en"
