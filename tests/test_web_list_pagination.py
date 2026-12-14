from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from test_editorial_api import editorial_client as editorial_client
from test_security_api import _OWNER_PASSWORD, create_owner, login
from test_web_own_release import _editor_page, pw

pytestmark = pytest.mark.postgres


def _pager(page: Any, title: str) -> Any:
    return page.get_by_role("navigation", name=title, exact=True)


async def _next(page: Any, title: str) -> None:
    nav = _pager(page, title)
    await nav.get_by_role("button", name="Вперёд", exact=True).click()
    await pw.expect(nav).to_contain_text("Страница 2 из ")
    await pw.expect(nav.locator('[aria-current="page"]')).to_have_text("2")


async def test_paged_registries_and_links_to_other_pages(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platforms = [{"id": str(i), "name": f"Площадка {i}", "destinations": []} for i in range(13)]
    datasets = {
        "/channels": platforms,
        "/channels/adapters": [{"key": f"adapter{i}"} for i in range(13)],
        "/channels/adapter-requests": [
            {**platform, "platform_id": platform["id"]} for platform in platforms
        ],
        "/tags": [{"id": str(i), "name": f"#tag{i}"} for i in range(13)],
        "/auth/actors": [
            {"actor_id": str(i), "login": f"user{i}", "roles": ["editor"], "telegram_user_id": None}
            for i in range(13)
        ],
    }

    async def respond(route: Any) -> None:
        url = urlsplit(route.request.url)
        key = url.path.removeprefix("/api/v1")
        if key in datasets:
            await route.fulfill(json=datasets[key])
        elif key.startswith("/sources/"):
            params = parse_qs(url.query)
            assert params["include_total"] == ["true"]
            offset = int(params["offset"][0])
            await route.fulfill(
                json=[
                    {"id": str(i), "url": f"https://example.org/{i}", "display_name": f"Канал {i}"}
                    for i in range(offset, min(offset + int(params["limit"][0]), 13))
                ],
                headers={"X-Total-Count": "13"},
            )
        else:
            await route.fallback()

    async with _editor_page(client) as page:
        await page.route("**/api/v1/**", respond)
        await page.set_viewport_size({"width": 390, "height": 840})
        for section, title in (
            ("internal-sources", "Внутренние источники"),
            ("external-sources", "Внешние источники"),
            ("tags", "Теги"),
            ("settings/users", "Пользователи"),
        ):
            await page.goto(str(client.base_url.join(f"/manage/{section}")))
            await _next(page, title)
            nav = _pager(page, title)
            await pw.expect(nav).to_contain_text("13 записей")
            await pw.expect(nav.get_by_role("button", name="Вперёд")).to_be_disabled()
            assert await nav.evaluate("node => node.scrollWidth <= node.clientWidth")
            if section == "tags":
                await pw.expect(page.get_by_label("#tag12", exact=True)).to_be_visible()
        await page.goto(str(client.base_url.join("/manage/settings/languages")))
        await _next(page, "Рабочие языки")
        await page.get_by_label("Поиск языка").fill("Русский")
        await pw.expect(_pager(page, "Рабочие языки")).to_contain_text("Страница 1 из 1")
        await page.goto(str(client.base_url.join("/manage/settings/platforms")))
        await _next(page, "Заявки на адаптеры")
        await _next(page, "Готовые адаптеры")
        await pw.expect(_pager(page, "Подключённые площадки")).to_contain_text("Страница 1 из 2")
        await page.get_by_role("link", name="Площадка 12", exact=True).click()
        await pw.expect(page.locator("#platform-12[open]")).to_be_visible()
        for title in ("Подключённые площадки", "Заявки на адаптеры", "Готовые адаптеры"):
            await pw.expect(_pager(page, title)).to_contain_text("Страница 2 из 2")


async def test_report_and_measurement_pages_are_independent(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    published = "2026-12-15T09:00:00Z"
    rows = [
        {
            "attempt_id": str(i),
            "title": f"Пост {i}",
            "tags": [],
            "language": "ru",
            "platform_name": "Канал",
            "confirmed_at": published,
        }
        for i in range(13)
    ]
    samples = [
        {"source": f"Источник {i}", "measured_at": published, "metrics": {}, "schema_version": 1}
        for i in range(13)
    ]

    async def respond(route: Any) -> None:
        url = urlsplit(route.request.url)
        params = parse_qs(url.query)
        data = samples if url.path.endswith("/snapshots") else rows
        start = int(params["offset"][0])
        assert params["include_total"] == ["true"]
        await route.fulfill(
            json=data[start : start + int(params["limit"][0])],
            headers={"X-Total-Count": str(len(data))},
        )

    async with _editor_page(client) as page:
        await page.route("**/api/v1/analytics/publications**", respond)
        await page.goto(str(client.base_url.join("/manage/reports")))
        await pw.expect(_pager(page, "Группы отчёта")).to_contain_text("0 записей")
        reveal = page.get_by_role("button", name="Показать замеры")
        await reveal.first.click()
        await reveal.first.click()
        await _next(page, "Замеры · Пост 0")
        await pw.expect(_pager(page, "Замеры · Пост 1")).to_contain_text("Страница 1 из 2")
        await _next(page, "История публикаций")
        await page.get_by_role("button", name="Показать", exact=True).click()
        await pw.expect(page.get_by_role("heading", name="Пост 12")).to_be_visible()
        await _pager(page, "История публикаций").get_by_text("Назад").click()
        await reveal.first.click()
        await pw.expect(_pager(page, "Замеры · Пост 0")).to_contain_text("Страница 2 из 2")


async def test_overview_and_calendar_page_each_list_separately(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = {"id": "1", "name": "Канал"}
    names = [f"Запись {i}" for i in range(13)]
    entries = [
        {"draft_id": str(i), "title": name, "destinations": []} for i, name in enumerate(names)
    ]
    datasets = {
        "/overview/queue": {"counts": {}, "sources": [{"name": x, "counts": {}} for x in names]},
        "/overview/audience": {
            "channels": 13,
            "subscribers": 13,
            "platforms": [{"name": x, "subscribers": 1} for x in names],
        },
        "/content/media-plan/platforms": [platform],
        "/content/media-plan": {
            "platform": platform,
            "timezone": "UTC",
            "days": [
                {"date": f"2026-12-{i:02d}", "entries": entries if i == 1 else []}
                for i in range(1, 15)
            ],
            "unscheduled": entries,
        },
    }

    async def respond(route: Any) -> None:
        path = urlsplit(route.request.url).path.removeprefix("/api/v1")
        if path in datasets:
            await route.fulfill(json=datasets[path])
        else:
            await route.fallback()

    async with _editor_page(client) as page:
        await page.route("**/api/v1/**", respond)
        await page.goto(str(client.base_url.join("/manage")))
        for title in ("По источникам", "По площадкам"):
            await page.locator("summary").filter(has_text=title).click()
        await _next(page, "По источникам")
        await pw.expect(_pager(page, "По площадкам")).to_contain_text("Страница 1 из 2")
        await page.goto(str(client.base_url.join("/manage/distribution")))
        await page.get_by_label("Площадка публикации").select_option("1")
        daily = "Публикации за 2026-12-01"
        await _next(page, daily)
        await _next(page, "Дни медиаплана")
        await _next(page, "Ожидают даты выпуска")
        await _pager(page, "Дни медиаплана").get_by_text("Назад").click()
        for title in (daily, "Ожидают даты выпуска"):
            await pw.expect(_pager(page, title)).to_contain_text("Страница 2 из 2")


async def test_post_form_keeps_selections_on_other_pages(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    channels = [
        {
            "name": f"Канал {i}",
            "enabled": True,
            "destinations": [{"enabled": True, "language": "ru", "url": "https://example.org"}],
        }
        for i in range(14)
    ]
    tags = [{"name": f"#tag{i}", "id": str(i)} for i in range(14)]

    async with _editor_page(client) as page:
        await page.route("**/api/v1/channels", lambda route: route.fulfill(json=channels))
        await page.route("**/api/v1/tags", lambda route: route.fulfill(json=tags))
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        await page.get_by_label("Заголовок", exact=True).fill("Проверка выбора")
        await page.get_by_label("Текст", exact=True).fill("Проверка перехода по страницам.")
        await page.get_by_role("checkbox", name="Канал 0", exact=True).check()
        await _next(page, "Площадки публикации")
        await page.get_by_role("checkbox", name="Канал 13", exact=True).check()
        all_channels = page.get_by_role("checkbox", name="Все площадки")
        assert await all_channels.evaluate("n => new FormData(n.form).getAll('platform')") == [
            "Канал 0",
            "Канал 13",
        ]
        await all_channels.check()
        assert (
            await all_channels.evaluate("n => new FormData(n.form).getAll('platform').length") == 14
        )
        await all_channels.uncheck()
        await page.get_by_role("button", name="К согласованию и публикации").click()
        section = page.locator("summary").filter(has_text="Хештеги")
        await section.click()
        for i in range(4):
            await page.get_by_role("checkbox", name=f"#tag{i}", exact=True).check()
        await _next(page, "Хештеги")
        await page.get_by_role("checkbox", name="#tag12", exact=True).check()
        await pw.expect(section).to_contain_text("5 из 5")
        await pw.expect(page.get_by_role("checkbox", name="#tag13")).to_be_disabled()
        await _pager(page, "Хештеги").get_by_text("Назад").click()
        await pw.expect(page.get_by_role("checkbox", name="#tag0", exact=True)).to_be_checked()
        await pw.expect(page.get_by_role("checkbox", name="#tag4", exact=True)).to_be_disabled()
