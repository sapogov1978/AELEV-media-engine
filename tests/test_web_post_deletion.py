from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from test_development_release import _draft_news
from test_development_release import development_publication as development_publication
from test_publication_targets import PublicationFixturePublisher, Sessions
from test_security_api import csrf
from test_source_removal import _news
from test_web_own_release import _editor_page, pw

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.development_queue import pending_development_news
from aelev_media_engine.sources.service import active_development_sources

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"


async def test_remove_one_internal_post_leaves_next_news_in_both_queues(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
) -> None:
    client, _ = development_publication
    source, revisions = await _news(client, database_sessions, 0)
    draft_id = await _draft_news(client, revisions[0])
    before = (await client.get(_CONTENT + "/development")).json()
    assert before["blocked_by"]["draft_id"] == draft_id
    async with _editor_page(client) as page:
        drafts = page.locator("#post-drafts")
        remove = drafts.get_by_role("button", name="Удалить", exact=True)
        page.once("dialog", lambda dialog: dialog.accept())
        await remove.click()
        await pw.expect(drafts.get_by_text("Черновиков пока нет.")).to_be_visible()
        await pw.expect(drafts.get_by_text("0 записей")).to_be_visible()
    assert (await client.get(source)).status_code == 200
    assert (await client.get(f"{_CONTENT}/{draft_id}")).status_code == 404
    after = (await client.get(_CONTENT + "/development")).json()
    assert after["blocked_by"]["source_revision_id"] == str(revisions[1])
    editor = await editor_principal(client, database_sessions)
    async with database_sessions() as session:
        sources = await active_development_sources(session)
        pending = [
            news
            async for news in pending_development_news(
                session, editor, sources, platform_id=uuid4()
            )
        ]
        assert [item.revision_id for item in pending] == revisions[1:]


async def test_external_delete_confirm_and_return_from_card_with_search(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
) -> None:
    client, _ = development_publication
    title = "Разовый комментарий"
    result = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "ru",
            "title": title,
            "text": "Содержание поста.",
            "url": "https://original.test/comment",
            "published_at": utc_now().isoformat(),
        },
    )
    assert result.status_code == 201, result.text
    path = f"{_CONTENT}/{result.json()['id']}"
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Посты из внешних источников").click()
        await pw.expect(page.locator("#post-drafts").get_by_text(title)).to_be_visible()
        search = page.get_by_label("Поиск по заголовку")
        await search.fill("Нет совпадений")
        await page.get_by_role("button", name="Найти", exact=True).click()
        drafts = page.locator("#post-drafts")
        await pw.expect(drafts.get_by_text("Черновиков пока нет.")).to_be_visible()
        await search.fill("Разовый")
        await page.get_by_role("button", name="Найти", exact=True).click()
        dialogs = []

        async def dismiss(dialog: Any) -> None:
            dialogs.append(dialog.message)
            await dialog.dismiss()

        page.once("dialog", dismiss)
        await drafts.get_by_role("button", name="Удалить", exact=True).click()
        assert title in dialogs[0]
        assert (await client.get(path)).status_code == 200
        await drafts.get_by_role("button", name="Открыть черновик").click()
        await pw.expect(page.get_by_role("button", name="Назад к списку")).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        await page.get_by_role("button", name="Удалить черновик", exact=True).click()
        await pw.expect(drafts.get_by_text("Черновиков пока нет.")).to_be_visible()
        await pw.expect(search).to_have_value("Разовый")
        await pw.expect(page.get_by_text("Черновик удалён.", exact=True)).to_be_visible()
    assert (await client.get(path)).status_code == 404


async def test_remove_archived_post_does_not_remove_its_replacement(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
) -> None:
    client, _ = development_publication
    _, revisions = await _news(client, database_sessions, 0)
    old = await _draft_news(client, revisions[0])
    async with database_sessions.begin() as session:
        (await session.get_one(Draft, UUID(old))).archived_at = utc_now()
    replacement = await _draft_news(client, revisions[0])
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Скисшие посты").click()
        archive = page.locator("#archived-posts")
        page.once("dialog", lambda dialog: dialog.accept())
        await archive.get_by_role("button", name="Удалить", exact=True).click()
        await pw.expect(archive.get_by_text("Архив пуст.")).to_be_visible()
    assert (await client.get(f"{_CONTENT}/{old}")).status_code == 404
    assert (await client.get(f"{_CONTENT}/{replacement}")).status_code == 200
    queue = (await client.get(_CONTENT + "/development")).json()
    assert queue["blocked_by"]["draft_id"] == replacement


async def test_delete_new_draft_without_archiving_keeps_published_version(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta

    from test_publication_media_plan import (
        _deliver,
        _external,
        _plan,
        _register_platform,
        _schedule,
        _set_clock,
    )

    client, publisher = development_publication
    now = (utc_now() - timedelta(days=2)).replace(hour=12, minute=0)
    _set_clock(monkeypatch, lambda: now)
    platform = await _register_platform(client, database_sessions, "Канал", "revised")
    draft_id = await _external(client, database_sessions, "order-book", now - timedelta(hours=2))
    path = f"{_CONTENT}/{draft_id}"
    await _schedule(client, draft_id, platform)
    original = (await client.get(path)).json()
    assert not original["can_delete"]
    plan = (await client.get(_plan(platform))).json()
    [entry] = [row for day in plan["days"] for row in day["entries"] if row["draft_id"] == draft_id]
    now = datetime.fromisoformat(entry["scheduled_at"])
    await _deliver(database_sessions, publisher, lambda: now)
    now += timedelta(minutes=1)
    await _deliver(database_sessions, publisher, lambda: now)
    published = (await client.get(_CONTENT + "/feed")).json()["posts"]
    assert len(published) == len(publisher.sent) == 3
    title = "Новая версия анализа"
    edited = await client.patch(
        path,
        headers=csrf(client),
        json={
            "version": original["version"],
            "language": "ru",
            "title": title,
            "text": "Новая редакция текста.",
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["can_delete"]
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Посты из внешних источников").click()
        drafts = page.locator("#post-drafts")
        await pw.expect(drafts.get_by_text(title)).to_be_visible()
        await pw.expect(drafts.get_by_role("button", name="Удалить", exact=True)).to_be_visible()
        await drafts.get_by_role("button", name="Открыть черновик").click()
        page.once("dialog", lambda dialog: dialog.accept())
        await page.locator("#post-preview").get_by_role("button", name="Удалить черновик").click()
        await pw.expect(drafts.get_by_text("Черновиков пока нет.")).to_be_visible()
    assert (await client.get(path)).status_code == 404
    archived = (await client.get(_CONTENT, params={"archived": True})).json()
    assert all(item["id"] != draft_id for item in archived)
    async with database_sessions() as session:
        draft = await session.get_one(Draft, UUID(draft_id))
        assert draft.deleted_at is not None and draft.archived_at is None
    assert (await client.get(_CONTENT + "/feed")).json()["posts"] == published
    now += timedelta(hours=1)
    await _deliver(database_sessions, publisher, lambda: now)
    assert len(publisher.sent) == len(published)


async def test_edited_draft_waits_for_receipt_and_cancels_only_unsent_targets(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, timedelta
    from zoneinfo import ZoneInfo

    from sqlalchemy import select, update
    from test_development_release import _dispatch_due_publications, _schedule_news
    from test_publication_media_plan import _register_platform
    from test_publication_targets import PUBLICATION_FIXTURE_KEY

    from aelev_media_engine.job_models import Job
    from aelev_media_engine.publication import automatic_worker, media_plan
    from aelev_media_engine.publication.automatic_models import AutomaticDeliveryIntent
    from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries

    client, publisher = development_publication
    platform = await _register_platform(client, database_sessions, "Переводы", "versions")
    _, revisions = await _news(client, database_sessions, 0)
    await _schedule_news(client, database_sessions, revisions[0], platform["name"])
    [post] = (await client.get(_CONTENT, params={"source_group": "internal"})).json()
    path = f"{_CONTENT}/{post['id']}"
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    async with database_sessions.begin() as session:
        await enqueue_due_automatic_deliveries(
            session, now, 30, adapter_keys={PUBLICATION_FIXTURE_KEY}
        )
    await _dispatch_due_publications(database_sessions, publisher, now, max_jobs=1)
    assert len(publisher.sent) == 1
    edited = await client.patch(
        path,
        headers=csrf(client),
        json={"version": post["version"], "language": "ru", "text": "Дополнение после выпуска."},
    )
    assert edited.status_code == 200, edited.text
    assert not edited.json()["can_delete"]
    params = {"version": edited.json()["version"]}
    waiting = await client.delete(path, headers=csrf(client), params=params)
    assert waiting.status_code == 409 and "подтверждения отправки" in waiting.text
    async with database_sessions.begin() as session:
        await session.execute(
            update(Job)
            .where(Job.kind == automatic_worker.AUTOMATIC_DELIVERY_KIND, Job.attempts == 0)
            .values(available_at=now + timedelta(hours=1))
        )
    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now, max_jobs=1)
    assert (await client.get(path)).json()["can_delete"]
    removed = await client.delete(path, headers=csrf(client), params=params)
    assert removed.status_code == 204, removed.text
    async with database_sessions() as session:
        targets = (
            await session.scalars(
                select(AutomaticDeliveryIntent).where(
                    AutomaticDeliveryIntent.draft_id == UUID(post["id"])
                )
            )
        ).all()
        assert len(targets) == 3
        assert {row.destination_id for row in targets if row.cancelled_at is None} == {
            publisher.sent[0].destination_id
        }
    now += timedelta(hours=2)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 1
    assert len((await client.get(_CONTENT + "/feed")).json()["posts"]) == 1
