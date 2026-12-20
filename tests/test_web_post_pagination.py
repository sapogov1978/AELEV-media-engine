from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from test_editorial_api import editorial_client as editorial_client
from test_editorial_selection import _PERMISSIONS, _event, _observe
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login
from test_web_own_release import _editor_page, pw

from aelev_media_engine.editorial.selection import (
    SELECTION_KIND,
    build_selection_handler,
    enqueue_due_selection,
)
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres


async def _expect_single_page(pager: Any, count: str) -> None:
    await pw.expect(pager.get_by_role("status")).to_have_text(f"Страница 1 из 1 · {count}")
    await pw.expect(pager.get_by_role("button")).to_have_text(["Назад", "1", "Вперёд"])
    await pw.expect(pager.locator("button:enabled")).to_have_count(0)
    await pw.expect(pager.locator('[aria-current="page"]')).to_have_text("1")


async def test_own_draft_pages_keep_composer_and_recover_after_deletion(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for i in range(13):
        response = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={"language": "ru", "title": f"Пост {i}", "text": "Текст поста."},
        )
        assert response.status_code == 201, response.text
        if i == 0:
            first = response.json()["id"]
            for version in range(1, 13):
                saved = await client.patch(
                    f"/api/v1/content/{first}",
                    headers=csrf(client),
                    json={"language": "ru", "version": version, "text": f"Правка {version}"},
                )
                assert saved.is_success, saved.text
    path = "/api/v1/content?source_group=own&release_approved=false&include_total=true"
    filtered = await client.get(path + "&search=пост%201&limit=1&offset=2")
    assert filtered.headers["X-Total-Count"] == "4" and len(filtered.json()) == 1

    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Написать свой пост").click()
        pager = page.get_by_role("navigation", name="Черновики своих постов", exact=True)
        await pw.expect(pager.get_by_text("Назад")).to_be_disabled()
        await pager.get_by_text("Вперёд").click()
        await pw.expect(pager.get_by_text("Вперёд")).to_be_disabled()
        await pw.expect(page.get_by_text("Пост 0", exact=True)).to_be_visible()
        await page.get_by_role("button", name="Открыть черновик").click()
        history = page.get_by_role("navigation", name="История правок", exact=True)
        await history.get_by_role("button", name="Вперёд").click()
        await pw.expect(history).to_contain_text("Страница 2 из 2")
        await pw.expect(page.locator(".editorial-edit-history li")).to_have_count(1)
        await page.get_by_role("button", name="Назад к списку").click()
        await pw.expect(pager).to_contain_text("Страница 2 из 2")
        text = page.get_by_label("Текст", exact=True)
        await text.fill("Новый пост в работе")
        await pager.get_by_text("Назад").click()
        await pw.expect(pager).to_contain_text("Страница 1 из 2")
        await pager.get_by_role("button", name="2", exact=True).click()
        await pw.expect(page.get_by_role("button", name="Удалить")).to_have_count(1)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.get_by_role("button", name="Удалить").click()
        await pw.expect(page.get_by_text("Черновик удалён.")).to_be_visible()
        await _expect_single_page(pager, "12 записей")
        await pw.expect(page.get_by_role("button", name="Открыть черновик")).to_have_count(12)
        await pw.expect(text).to_have_value("Новый пост в работе")


async def test_post_tabs_and_nested_lists_page_independently(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    calls: list[tuple[str, int]] = []

    async def respond(route: Any) -> None:
        url = urlsplit(route.request.url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if "include_total" not in query:
            await route.fallback()
            return
        key = url.path.rsplit("/", 1)[-1]
        if key == "inbox":
            assert query["kind"] == "external" and "view" not in query
        if "source_group" in query:
            key = query["source_group"] + query["release_approved"]
        offset = int(query["offset"])
        calls.append((key, offset))
        total = 25 if query.get("search") else 110
        if query.get("search") == "редкая тема":
            total = {"externalfalse": 2, "externaltrue": 0, "feed": 5}[key]
        items = [
            {
                "id": str(UUID(int=i + 1)),
                "title": f"{key} {i}",
                "language": "ru",
                "candidate_status": "pending",
                "source_name": f"Источник {i}",
                "url": "https://example.com/post",
                "status": "awaiting_comment",
                "text": "Текст",
            }
            for i in range(offset, min(offset + int(query["limit"]), total))
        ]
        await route.fulfill(
            json={"platforms": [], "posts": items} if key == "feed" else items,
            headers={"X-Total-Count": str(total)},
        )

    async with _editor_page(client) as page:
        await page.route("**/api/v1/content**", respond)
        await page.reload()

        def pager(title: str) -> Any:
            return page.get_by_role("navigation", name=title, exact=True)

        async def click(title: str) -> None:
            await page.get_by_role("button", name=title, exact=True).click()

        async def turn(title: str, label: str, number: int, last: int = 10) -> None:
            nav = pager(title)
            await nav.get_by_role("button", name=label, exact=True).click()
            await pw.expect(nav).to_contain_text(f"Страница {number} из {last}")
            await pw.expect(nav.locator("[aria-current=page]")).to_have_text(str(number))

        drafts, approved = "Черновики", "Согласованные посты"
        await pw.expect(pager(drafts)).to_contain_text("Страница 1 из 10")
        await pw.expect(page.locator("#post-drafts .post-list > nav:first-child")).to_be_visible()
        await pw.expect(
            page.locator("#approved-posts .post-list > nav:first-child")
        ).to_be_visible()
        await pw.expect(pager("Черновики · внизу")).to_be_visible()
        calls.clear()
        await turn("Черновики · внизу", "Вперёд", 2)
        await pw.expect(pager(drafts)).to_contain_text("Страница 2 из 10")
        await turn(approved, "10", 10)
        assert calls == [("internalfalse", 12), ("internaltrue", 108)]
        await pw.expect(page.get_by_text("internalfalse 12", exact=True)).to_be_visible()
        await pw.expect(pager(approved).get_by_text("Вперёд")).to_be_disabled()
        await turn(approved, "Назад", 9)
        await click("Посты из внешних источников")
        forwards = "Пересылки из Telegram"
        await turn(forwards, "3", 3)
        await pw.expect(pager(drafts)).to_contain_text("Страница 1 из 10")
        await pw.expect(page.get_by_text("Материалы из источников", exact=True)).to_be_visible()
        await turn("Оригиналы из источников", "2", 2)
        await pw.expect(page.get_by_text("Ручной разбор", exact=True)).to_have_count(0)
        await pw.expect(page.locator(".source-materials-list .card")).to_have_count(12)
        await turn(drafts, "10", 10)
        await pw.expect(pager("Оригиналы из источников")).to_contain_text("Страница 2 из 10")
        await pw.expect(pager(forwards)).to_contain_text("Страница 3 из 10")
        await page.get_by_label("Поиск по заголовку").fill("поиск")
        await click("Найти")
        await pw.expect(pager(drafts)).to_contain_text("Страница 1 из 3")
        await turn(approved, "2", 2, 3)
        await click("Скисшие посты")
        await turn("Скисшие", "2", 2)
        archive = "Архив несогласованных материалов"
        await turn(archive, "3", 3)
        await pw.expect(pager("Скисшие")).to_contain_text("Страница 2 из 10")
        await click("Лента")
        await turn("Лента", "10", 10)
        await page.get_by_label("Поиск по постам").fill("поиск")
        await click("Найти")
        await pw.expect(pager("Лента")).to_contain_text("Страница 1 из 3")
        await click("Посты из внутренних источников")
        await pw.expect(pager(drafts)).to_contain_text("Страница 2 из 10")
        await pw.expect(pager(approved)).to_contain_text("Страница 9 из 10")
        await pw.expect(page.get_by_label("Поиск по заголовку")).to_have_value("")
        await page.set_viewport_size({"width": 375, "height": 730})
        await turn(approved, "1", 1)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await click("Посты из внешних источников")
        await pw.expect(pager(approved)).to_contain_text("Страница 2 из 3")
        await pw.expect(page.get_by_label("Поиск по заголовку")).to_have_value("поиск")
        await pw.expect(pager("Оригиналы из источников")).to_contain_text("Страница 2 из 10")
        await page.get_by_label("Поиск по заголовку").fill("редкая тема")
        await click("Найти")
        await _expect_single_page(pager(drafts), "2 записи")
        await pw.expect(pager(approved)).to_contain_text("0 записей")
        await pw.expect(pager(approved).locator("button:enabled")).to_have_count(0)
        await pw.expect(page.get_by_text("Согласованных постов пока нет.")).to_be_visible()
        await click("Лента")
        await page.get_by_label("Поиск по постам").fill("редкая тема")
        await click("Найти")
        await _expect_single_page(pager("Лента"), "5 записей")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_external_original_filter_includes_sources_beyond_first_page(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        rare, _ = await _observe(
            session, editor, "rare", (_event("rare-article"),), permissions=_PERMISSIONS
        )
        await _observe(
            session,
            editor,
            "frequent",
            tuple(_event(f"news-{i}") for i in range(13)),
            permissions=_PERMISSIONS,
        )
    await run_batch(database_sessions, build_job_handlers(None))
    await run_batch(
        database_sessions,
        {SELECTION_KIND: build_selection_handler()},
        schedule_due=enqueue_due_selection,
    )
    response = await client.get("/api/v1/content/inbox/sources")
    assert response.status_code == 200, response.text
    assert [(v["name"], v["total"]) for v in response.json()] == [("frequent", 13), ("rare", 1)]
    url = f"/api/v1/content/inbox?kind=external&source_id={rare}&include_total=true"
    filtered = await client.get(url + "&offset=1")
    assert filtered.headers["X-Total-Count"] == "1" and filtered.json() == []
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Посты из внешних источников").click()
        control = page.get_by_label("Источник оригиналов")
        await pw.expect(control.locator("option")).to_have_text(
            ["Все источники · 14", "frequent · 13", "rare · 1"]
        )
        cards = page.locator(".source-materials-list .card")
        await pw.expect(cards).to_have_count(12)
        await pw.expect(cards.get_by_text("rare-article", exact=True)).to_have_count(0)
        await control.select_option(str(rare))
        await pw.expect(cards).to_have_count(1)
        await pw.expect(cards).to_contain_text("rare-article")
        await cards.get_by_role("button", name="Отклонить").click()
        await pw.expect(cards).to_have_count(0)
        await pw.expect(control).to_have_value(str(rare))
        await pw.expect(control.locator("option")).to_have_text(
            ["Все источники · 13", "frequent · 13", "rare · 0"]
        )
        await control.select_option("")
        await pw.expect(cards).to_have_count(12)
