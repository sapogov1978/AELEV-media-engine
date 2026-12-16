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
