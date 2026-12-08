from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
import test_own_release_translations
from httpx import AsyncClient
from test_editorial_translation import _jobs_for
from test_own_release_translations import ReleaseFixture
from test_publication_targets import Sessions

from aelev_media_engine.security.sessions import CSRF_COOKIE, SESSION_COOKIE

release_client = test_own_release_translations.release_client
pw = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.postgres


@pytest.fixture
async def editor_page(release_client: ReleaseFixture) -> AsyncIterator[Any]:
    client, _, _ = release_client
    origin = str(client.base_url).rstrip("/")

    async def serve_from_app(route: Any) -> None:
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != urlsplit(origin).netloc:
            await route.abort()
            return
        response = await client.request(
            request.method,
            url.path + (f"?{url.query}" if url.query else ""),
            headers=await request.all_headers(),
            content=request.post_data_buffer,
        )
        await route.fulfill(
            status=response.status_code,
            headers={
                k: v
                for k, v in response.headers.items()
                if k not in {"content-encoding", "content-length", "set-cookie"}
            },
            body=response.content,
        )

    async with pw.async_playwright() as playwright:
        chromium = playwright.chromium
        channel = None if Path(chromium.executable_path).exists() else "chrome"
        browser = await chromium.launch(channel=channel)
        try:
            context = await browser.new_context()
            await context.add_cookies(
                [
                    {
                        "name": key,
                        "value": client.cookies[key],
                        "url": origin,
                        "secure": True,
                        "httpOnly": key == SESSION_COOKIE,
                    }
                    for key in (SESSION_COOKIE, CSRF_COOKIE)
                ]
            )
            await context.route("**/*", serve_from_app)
            page = await context.new_page()
            await page.goto(origin + "/manage/posts")
            yield page
        finally:
            await browser.close()


@pytest.mark.parametrize("now", [True, False], ids=["now", "scheduled"])
async def test_own_buttons_after_choosing_language_and_platform(
    editor_page: Any, release_client: ReleaseFixture, database_sessions: Sessions, now: bool
) -> None:
    client: AsyncClient = release_client[0]
    page = editor_page
    await page.get_by_role("button", name="Написать свой пост", exact=True).click()
    await page.get_by_label("Заголовок", exact=True).fill("Проверка выпуска")
    await page.get_by_label("Текст", exact=True).fill("Оригинал для проверки выпуска.")
    await page.get_by_role("button", name="К согласованию и публикации").click()
    immediate = page.get_by_role("button", name="Опубликовать сейчас", exact=True)
    queue = page.get_by_role("button", name="Опубликовать в очередь", exact=True)
    await pw.expect(immediate).to_be_disabled()
    await pw.expect(queue).to_be_disabled()
    async with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/review")
    ) as reviewing:
        await page.get_by_role("button", name="Согласовать оригинал").click()
    reviewed = await reviewing.value
    assert reviewed.ok
    post_id = (await reviewed.json())["draft_id"]
    await pw.expect(queue).to_be_enabled()
    await pw.expect(immediate).to_be_disabled()

    time_zone = ZoneInfo("Europe/Belgrade")
    slot = (datetime.now(time_zone) + timedelta(days=7)).replace(second=0, microsecond=0)
    date_field = page.locator("input[type=datetime-local]")
    if not now:
        await date_field.fill(slot.strftime("%Y-%m-%dT%H:%M"))
    await page.get_by_role("checkbox", name="Все языки", exact=True).uncheck()
    await pw.expect(queue).to_be_disabled()
    await pw.expect(
        page.get_by_text("Выберите хотя бы один язык публикации.", exact=True)
    ).to_be_visible()
    await page.get_by_role("checkbox", name="Английский", exact=True).check()
    await page.get_by_role("checkbox", name="Площадка", exact=True).check()
    await pw.expect(immediate).to_be_enabled()
    await pw.expect(queue).to_be_enabled()
    assert await _jobs_for(database_sessions, post_id) == []
    draft = (await client.get(f"/api/v1/content/{post_id}")).json()
    assert draft["release_languages"] == ["en"]
    if not now:
        await pw.expect(date_field).to_have_value(slot.strftime("%Y-%m-%dT%H:%M"))
    async with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/approvals/" + post_id)
    ) as publishing:
        await (immediate if now else queue).click()
    published = await publishing.value
    assert published.ok, await published.text()
    release = await published.json()
    assert release["publish_now"] is now
    if not now:
        assert datetime.fromisoformat(release["scheduled_at"]) == slot
    jobs = await _jobs_for(database_sessions, post_id)
    assert [job.payload["target_language"] for job in jobs] == ["en"]
