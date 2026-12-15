from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
import test_editorial_images
import test_own_release_translations
from httpx import AsyncClient
from pydantic import SecretStr
from test_editorial_api import editorial_client as editorial_client
from test_editorial_images import _png, _upload
from test_editorial_images import image_storage as image_storage
from test_editorial_translation import _approve_original, _jobs_for
from test_own_release_translations import ReleaseFixture
from test_publication_targets import Sessions, _choose, _platform, _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine.adapters.x import account as x_account
from aelev_media_engine.adapters.x.publisher import XPublisher
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse
from aelev_media_engine.security.sessions import CSRF_COOKIE, SESSION_COOKIE

release_client = test_own_release_translations.release_client
image_editor = test_editorial_images.editor
pw = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.postgres


@asynccontextmanager
async def _editor_page(client: AsyncClient) -> AsyncIterator[Any]:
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


async def _choose_file(page: Any) -> None:
    await page.locator('input[type="file"]').set_input_files(
        {"name": "post.png", "mimeType": "image/png", "buffer": _png("blue")}
    )


@pytest.fixture
async def editor_page(release_client: ReleaseFixture) -> AsyncIterator[Any]:
    async with _editor_page(release_client[0]) as page:
        yield page


async def test_draft_tag_limit_and_errors_stay_in_the_tag_section(editor_page: Any) -> None:
    page = editor_page
    await page.set_viewport_size({"width": 390, "height": 710})
    await page.get_by_role("button", name="Написать свой пост", exact=True).click()
    await page.get_by_label("Заголовок", exact=True).fill("Выбор хештегов")
    await page.get_by_label("Текст", exact=True).fill("Проверка пяти хештегов.")
    await page.get_by_role("button", name="К согласованию и публикации").click()
    title = page.locator("summary").filter(has_text="Хештеги")
    section = title.locator("..")
    boxes = section.get_by_role("checkbox")
    save = section.get_by_role("button", name="Сохранить теги")
    alert = section.get_by_role("alert")
    await title.click()
    for index in range(5):
        await boxes.nth(index).check()
    await pw.expect(title).to_contain_text("5 из 5")
    await pw.expect(section.locator("input:enabled")).to_have_count(5)
    await pw.expect(section.locator("input:checked:disabled")).to_have_count(0)
    await boxes.first.uncheck()
    await pw.expect(section.locator("input:disabled")).to_have_count(0)
    await boxes.nth(5).check()
    await pw.expect(boxes.first).to_be_disabled()

    # Имитировать восстановление браузером лишней отметки без события change.
    await boxes.first.evaluate("box => { box.checked = true; }")
    await save.click()
    await pw.expect(alert).to_contain_text("Можно выбрать не более 5 хештегов")
    await pw.expect(alert).to_be_in_viewport()
    await pw.expect(title).to_be_in_viewport()
    await pw.expect(page.locator("#status")).to_be_hidden()
    await boxes.first.uncheck()
    await pw.expect(alert).to_be_hidden()

    async def reject(route: Any) -> None:
        await route.fulfill(status=422, json={"detail": "Можно выбрать не более 5 хештегов."})

    await page.route("**/api/v1/content/*/tags", reject, times=1)
    await save.click()
    await pw.expect(alert).to_have_text("Можно выбрать не более 5 хештегов.")
    await pw.expect(alert).to_be_in_viewport()
    await pw.expect(page.locator("#status")).to_be_hidden()
    async with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/tags")
    ) as saving:
        await save.click()
    response = await saving.value
    assert response.ok and len((await response.json())["tags"]) == 5
    await pw.expect(save).to_be_hidden()
    await title.click()
    await pw.expect(section.locator("input:checked")).to_have_count(5)
    await pw.expect(section.locator("input:enabled")).to_have_count(5)
    await pw.expect(alert).to_be_hidden()


@pytest.mark.parametrize("now", [True, False], ids=["now", "scheduled"])
async def test_own_buttons_after_choosing_language_and_platform(
    editor_page: Any, release_client: ReleaseFixture, database_sessions: Sessions, now: bool
) -> None:
    client: AsyncClient = release_client[0]
    page = editor_page
    await page.get_by_role("button", name="Написать свой пост", exact=True).click()
    await page.get_by_label("Заголовок", exact=True).fill("Проверка выпуска")
    await page.get_by_label("Текст", exact=True).fill("Оригинал для проверки выпуска.")
    await _choose_file(page)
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
    await pw.expect(page.get_by_text("Языковые аккаунты", exact=True)).to_have_count(0)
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


async def test_publication_languages_follow_selected_platforms(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for name, slug, language in (("Первая", "first", "en"), ("Вторая", "second", "ru")):
        platform = _platform(name, slug)
        for account in platform["destinations"]:
            if account["language"] != language:
                account.update(enabled=False, url=None)
        await _register(client, platform)

    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        await page.get_by_label("Заголовок", exact=True).fill("Две площадки")
        await page.get_by_label("Текст", exact=True).fill("Проверка языков выпуска.")
        await _choose_file(page)
        await page.get_by_role("button", name="К согласованию и публикации").click()
        async with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/review")
        ) as reviewing:
            await page.get_by_role("button", name="Согласовать оригинал").click()
        draft_id = (await (await reviewing.value).json())["draft_id"]
        queue = page.get_by_role("button", name="Опубликовать в очередь", exact=True)
        await pw.expect(queue).to_be_enabled()
        english = page.get_by_role("checkbox", name="Английский", exact=True)
        russian = page.get_by_role("checkbox", name="Русский", exact=True)
        serbian = page.get_by_role("checkbox", name="Сербский латиницей", exact=True)
        all_languages = page.get_by_role("checkbox", name="Все языки", exact=True)
        await page.get_by_role("checkbox", name="Первая", exact=True).check()
        await pw.expect(queue).to_be_enabled()
        await pw.expect(english).to_be_checked()
        await pw.expect(russian).to_be_disabled()
        await pw.expect(russian).not_to_be_checked()
        await pw.expect(all_languages).to_be_checked()

        await page.get_by_role("checkbox", name="Все площадки", exact=True).check()
        await pw.expect(queue).to_be_enabled()
        await pw.expect(russian).to_be_enabled()
        await all_languages.uncheck()
        await all_languages.check()
        await pw.expect(serbian).to_be_disabled()
        await pw.expect(serbian).not_to_be_checked()
        await pw.expect(queue).to_be_enabled()
        path = f"/api/v1/approvals/{draft_id}"
        preview = (await client.get(path)).json()
        assert set(preview["release_languages"]) == {"ru", "en"}
        assert {(t["platform_name"], t["language"]) for t in preview["targets"]} == {
            ("Первая", "en"),
            ("Вторая", "ru"),
        }
        await page.get_by_role("checkbox", name="Первая", exact=True).uncheck()
        await pw.expect(queue).to_be_enabled()
        await pw.expect(english).to_be_disabled()
        await pw.expect(english).not_to_be_checked()
        await pw.expect(russian).to_be_checked()
        preview = (await client.get(path)).json()
        assert preview["release_languages"] == ["ru"]
        assert preview["selected_platform_names"] == ["Вторая"]


async def test_saved_draft_confirms_narrower_languages_after_channels_reload(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _register(
        client,
        {
            "name": "X",
            "destinations": [
                {"language": "en", "url": "https://x.com/editorial_test"},
                {"language": "ru", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
            ],
        },
    )
    created = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "ru", "text": "Старый черновик.", "author_approved": True},
    )
    draft = created.json()
    path = f"/api/v1/content/{draft['id']}"
    assert (await _upload(client, path, csrf(client), _png("blue"), draft["version"])).is_success
    await _approve_original(client, path)
    await _choose(client, draft["id"], 0, ["X"])
    async with _editor_page(client) as page:
        await page.route("**/api/v1/channels", lambda route: route.fulfill(status=503), times=1)
        await page.goto(str(client.base_url).rstrip("/") + "/manage/posts?post=" + draft["id"])
        await pw.expect(
            page.get_by_text("Не удалось загрузить площадки.", exact=False)
        ).to_be_visible()
        await page.get_by_role("button", name="Обновить карточку", exact=True).click()
        queue = page.get_by_role("button", name="Опубликовать в очередь", exact=True)
        await pw.expect(queue).to_be_disabled()
        await pw.expect(page.get_by_role("checkbox", name="Русский", exact=True)).to_be_disabled()
        await pw.expect(page.get_by_role("checkbox", name="Английский", exact=True)).to_be_checked()
        assert len((await client.get(path)).json()["release_languages"]) == 3
        await page.get_by_role("button", name="Сохранить выбор", exact=True).click()
        await pw.expect(queue).to_be_enabled()
        assert (await client.get(path)).json()["release_languages"] == ["en"]


@pytest.mark.parametrize("translate", [False, True], ids=["english-only", "awaiting-translation"])
async def test_english_post_can_queue_for_x_without_credentials(
    editorial_client: AsyncClient, database_sessions: Sessions, translate: bool
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    profile_url = "https://x.com/editorial_test"
    platform = await _register(
        client,
        {
            "name": "X",
            "destinations": [
                {"language": "en", "url": profile_url, "enabled": True},
                {"language": "ru", "url": "https://x.com/editorial_ru", "enabled": True}
                if translate
                else {"language": "ru", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
            ],
        },
    )
    account = next(item for item in platform["destinations"] if item["language"] == "en")
    assert platform["adapter"] == "x" and platform["enabled"] and account["enabled"]
    assert account["url"] == profile_url and account["control_route_id"] is None
    assert not platform["shared_credentials_configured"] and not account["credentials_configured"]
    title = "Platform update"
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        await page.locator("select[name=language]").select_option("en")
        await page.get_by_label("Заголовок", exact=True).fill(title)
        await page.get_by_label("Текст", exact=True).fill("A short editorial update for X.")
        await page.get_by_role("checkbox", name="X", exact=True).check()
        await _choose_file(page)
        await page.get_by_role("button", name="К согласованию и публикации").click()
        async with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/review")
        ) as reviewing:
            await page.get_by_role("button", name="Согласовать оригинал").click()
        response = await reviewing.value
        assert response.ok, await response.text()
        draft_id = (await response.json())["draft_id"]
        await pw.expect(page.get_by_role("checkbox", name="X", exact=True)).to_be_checked()
        all_languages = page.get_by_role("checkbox", name="Все языки", exact=True)
        serbian = page.get_by_role("checkbox", name="Сербский латиницей", exact=True)
        await pw.expect(serbian).to_be_disabled()
        await pw.expect(serbian).not_to_be_checked()
        await pw.expect(all_languages).to_be_checked()
        await all_languages.uncheck()
        await page.get_by_role("checkbox", name="Английский", exact=True).check()
        if translate:
            await page.get_by_role("checkbox", name="Русский", exact=True).check()
        else:
            await pw.expect(
                page.get_by_role("checkbox", name="Русский", exact=True)
            ).to_be_disabled()
        await pw.expect(all_languages).to_be_checked()
        queue = page.get_by_role("button", name="Опубликовать в очередь", exact=True)
        await pw.expect(queue).to_be_enabled()
        await pw.expect(
            page.get_by_role("button", name="Опубликовать сейчас", exact=True)
        ).to_be_disabled()
        await pw.expect(page.locator("input[type=datetime-local]")).to_have_value("")
        draft = (await client.get(f"/api/v1/content/{draft_id}")).json()
        assert draft["language"] == "en"
        assert set(draft["release_languages"]) == ({"en", "ru"} if translate else {"en"})
        assert await _jobs_for(database_sessions, draft_id) == []
        release = page.locator("section").filter(
            has=page.get_by_role("heading", name="Публикация", exact=True)
        )
        english_note = release.get_by_text("X · Английский. Подключите аккаунт для отправки.")
        await pw.expect(english_note).to_be_visible()
        settings = english_note.get_by_role("link", name="Подключить X", exact=True)
        await pw.expect(settings).to_be_visible()
        settings_url = urljoin(page.url, await settings.get_attribute("href"))
        assert urlsplit(settings_url).path == "/manage/settings/platforms"
        assert urlsplit(settings_url).fragment == f"platform-{platform['id']}/access-shared"
        settings_page = await page.context.new_page()
        try:
            await settings_page.goto(settings_url)
            account_card = settings_page.locator(f'details[id="platform-{platform["id"]}"]')
            await pw.expect(account_card).to_have_js_property("open", True)
        finally:
            await settings_page.close()
        async with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/approvals/" + draft_id)
        ) as publishing:
            await queue.click()
        response = await publishing.value
        assert response.ok, await response.text()
        payload = response.request.post_data_json
        assert payload["publish_now"] is False and payload["scheduled_at"] is None
        submitted = await response.json()
        if translate:
            assert submitted["publish_now"] is False and submitted["draft_id"] == draft_id
        else:
            assert submitted["current"]
        own_drafts = page.get_by_role("heading", name="Черновики своих постов", exact=True).locator(
            ".."
        )
        await pw.expect(own_drafts.get_by_role("status")).to_contain_text(
            "Пост в очереди. Отправка ждёт подключения выбранного канала."
        )
        await pw.expect(own_drafts.get_by_text(title, exact=True)).to_have_count(0)
        active = await client.get(
            "/api/v1/content", params={"source_group": "own", "release_approved": False}
        )
        assert active.is_success, active.text
        assert draft_id not in {item["id"] for item in active.json()}
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        list_heading = page.get_by_role("heading", name="Черновики своих постов", exact=True)
        await pw.expect(list_heading).to_be_visible()
        await pw.expect(list_heading.locator("..").get_by_text(title, exact=True)).to_have_count(0)
        jobs = await _jobs_for(database_sessions, draft_id)
        assert [job.payload["target_language"] for job in jobs] == (["ru"] if translate else [])


@pytest.mark.parametrize("button", ["Сохранить черновик", "К согласованию и публикации"])
async def test_own_post_keeps_workflow_and_previews_saved_photo(
    image_editor: AsyncClient, button: str
) -> None:
    client = image_editor
    platform = _platform("Только английский", "english")
    for account in platform["destinations"]:
        if account["language"] != "en":
            account.update(enabled=False, url=None)
    await _register(client, platform)
    async with _editor_page(client) as page:
        await page.set_viewport_size({"width": 390, "height": 780})
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        await page.get_by_label("Заголовок", exact=True).fill("Готовим выпуск")
        await page.get_by_label("Текст", exact=True).fill("Оригинал для проверки фото.")
        await page.get_by_role("checkbox", name=platform["name"], exact=True).check()
        photo = {
            "name": "photo.png",
            "mimeType": "image/png",
            "buffer": _png("navy", size=(640, 320)),
        }
        await page.locator('input[type="file"]').set_input_files(photo)
        chosen = page.get_by_role("img", name="Выбранное фото", exact=True)
        await pw.expect(chosen).to_have_js_property("naturalWidth", 640)
        async with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/v1/content")
        ) as creating:
            await page.get_by_role("button", name=button, exact=True).click()
        draft_id = (await (await creating.value).json())["id"]
        heading = page.get_by_role("heading", name="Предпросмотр выпуска", exact=True)
        preview = heading.locator("..")
        image = preview.get_by_role("img", name="Фото публикации", exact=True)
        await pw.expect(heading).to_be_visible()
        if button == "Сохранить черновик":
            await pw.expect(page.get_by_role("heading", name="Текст поста")).to_be_in_viewport()
            to_preview = page.get_by_role("button", name="К предпросмотру", exact=True)
            title = page.get_by_label("Заголовок", exact=True)
            await title.fill("Несохранённая правка")
            await pw.expect(to_preview).to_be_disabled()
            await title.fill("Готовим выпуск")
            await to_preview.click()
        await pw.expect(heading).to_be_in_viewport()
        await pw.expect(page.get_by_label("Площадка предпросмотра")).to_be_hidden()
        await pw.expect(page.get_by_text("Черновики своих постов", exact=True)).to_have_count(0)
        await pw.expect(preview.get_by_text("Готовим выпуск", exact=True)).to_be_visible()
        await pw.expect(image).to_have_js_property("naturalWidth", 640)
        await pw.expect(
            page.get_by_role("checkbox", name=platform["name"], exact=True)
        ).to_be_checked()
        await page.get_by_role("button", name="Сохранить и перейти к согласованию").click()
        await pw.expect(heading).to_be_in_viewport()
        await page.get_by_role("button", name="Согласовать оригинал", exact=True).click()
        await pw.expect(page.get_by_role("button", name="Опубликовать в очередь")).to_be_enabled()
        await pw.expect(
            page.get_by_role("heading", name="Публикация", exact=True)
        ).to_be_in_viewport()
        await page.get_by_role("button", name="Назад к списку").click()
        await page.get_by_role("button", name="Открыть черновик", exact=True).click()
        await pw.expect(heading).to_be_in_viewport()
        await pw.expect(image).to_have_js_property("naturalWidth", 640)
        await pw.expect(image).to_be_in_viewport()
        await pw.expect(
            preview.get_by_text("Оригинал для проверки фото.", exact=True)
        ).to_be_visible()
        language = page.get_by_label("Язык предпросмотра")
        await pw.expect(language).to_have_value("ru")
        await language.select_option("en")
        await pw.expect(preview).to_contain_text("Перевод для этого языка ещё не запрошен.")
        await pw.expect(image).to_be_visible()
        await preview.get_by_text("Заменить фото", exact=True).click()
        await page.locator('input[type="file"]').set_input_files(
            {**photo, "buffer": _png("red", size=(320, 240))}
        )
        await pw.expect(chosen).to_have_js_property("naturalWidth", 320)
        await pw.expect(image).to_have_js_property("naturalWidth", 640)
        await page.get_by_role("button", name="Сохранить фото").click()
        await pw.expect(image).to_have_js_property("naturalWidth", 320)
        draft = (await client.get(f"/api/v1/content/{draft_id}")).json()
        assert draft["release_languages"] == ["en"]
        assert not draft["has_release_approval"]


async def test_own_photo_retry_preserves_the_draft(image_editor: AsyncClient) -> None:
    async with _editor_page(image_editor) as page:
        await page.get_by_role("button", name="Написать свой пост", exact=True).click()
        await page.get_by_label("Текст", exact=True).fill("Проверка загрузки фото.")
        await page.locator('input[type="file"]').set_input_files(
            {"name": "photo.png", "mimeType": "image/png", "buffer": _png("green", size=(80, 60))}
        )
        await page.route(
            "**/api/v1/content/*/image?image_id=*", lambda route: route.fulfill(status=503), times=1
        )
        await page.get_by_role("button", name="К согласованию и публикации").click()
        preview = page.get_by_role("heading", name="Предпросмотр выпуска").locator("..")
        await pw.expect(preview.get_by_role("alert")).to_contain_text("Не удалось загрузить фото")
        await pw.expect(preview.get_by_text("Проверка загрузки фото.")).to_be_visible()
        await preview.get_by_role("button", name="Загрузить фото ещё раз").click()
        await pw.expect(preview.get_by_role("img")).to_have_js_property("naturalWidth", 80)
        await pw.expect(preview.get_by_role("alert")).to_be_hidden()
        await pw.expect(preview.get_by_role("button", name="Согласовать оригинал")).to_be_enabled()


async def test_delete_own_draft_from_list(editor_page: Any, release_client: ReleaseFixture) -> None:
    page = editor_page
    client = release_client[0]
    await page.get_by_role("button", name="Написать свой пост", exact=True).click()
    await page.get_by_label("Заголовок", exact=True).fill("Черновик для удаления")
    await page.get_by_label("Текст", exact=True).fill("Текст черновика")
    async with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/api/v1/content")
    ) as creating:
        await page.get_by_role("button", name="Сохранить черновик", exact=True).click()
    draft = await (await creating.value).json()
    await page.get_by_role("button", name="Назад к списку").click()
    delete_button = page.get_by_role("button", name="Удалить", exact=True)
    page.once("dialog", lambda dialog: dialog.dismiss())
    await delete_button.click()
    await pw.expect(delete_button).to_be_enabled()
    assert (await client.get("/api/v1/content/" + draft["id"])).status_code == 200
    page.once("dialog", lambda dialog: dialog.accept())
    async with page.expect_response(lambda r: r.request.method == "DELETE") as deleting:
        await delete_button.click()
    assert (await deleting.value).status == 204
    await pw.expect(page.get_by_role("status").filter(has_text="Черновик удалён.")).to_be_visible()
    await pw.expect(delete_button).to_have_count(0)
    assert (await client.get("/api/v1/content/" + draft["id"])).status_code == 404


@pytest.mark.usefixtures("vault_settings")
@pytest.mark.parametrize("scenario", ["lost-response", "payment-required", "scheduled"])
async def test_connected_x_links_to_control_post_before_first_send(
    editorial_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    async def identity(_token: SecretStr) -> tuple[str, str]:
        return "1001", "editorial_test"

    monkeypatch.setattr(x_account, "authenticated_user", identity)
    sent = []

    async def create_post(
        _publisher: XPublisher, text: str, media_id: str | None, *, attempt_id: UUID
    ) -> ExternalResponse:
        sent.append(text)
        if scenario == "payment-required":
            return ExternalResponse(402, "application/json", {}, b"", "https://api.x.com/2/tweets")
        raise ExternalRequestError("timeout")

    monkeypatch.setattr(XPublisher, "_create_post", create_post)
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(
        client,
        {
            "name": "X",
            "credential_mode": "separate",
            "destinations": [
                {"language": "ru", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
                {
                    "language": "en",
                    "url": "https://x.com/editorial_test",
                    "credentials": {
                        "access_token": "fixture",
                        "refresh_token": "refresh",
                        "client_id": "client",
                    },
                },
            ],
        },
    )
    dest = next(item for item in platform["destinations"] if item["language"] == "en")
    assert dest["control_route_id"] and dest["qualified_at"] is None
    created = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={
            "language": "ru",
            "title": "Тестовый пост",
            "text": "Исходный текст.",
            "author_approved": True,
        },
    )
    assert created.status_code == 201
    draft = created.json()
    resource = "/api/v1/content/" + draft["id"]
    photo = await _upload(client, resource, csrf(client), _png("blue"), draft["version"])
    assert photo.is_success
    draft.update(photo.json())
    await _approve_original(client, resource)
    languages = await client.put(
        resource + "/release-languages",
        headers=csrf(client),
        json={"version": draft["version"], "languages": ["en"]},
    )
    assert languages.is_success, languages.text
    await _choose(client, draft["id"], 0, ["X"])
    async with _editor_page(client) as page:
        await page.goto(str(client.base_url).rstrip("/") + "/manage/posts?post=" + draft["id"])
        await pw.expect(page.get_by_role("button", name="Опубликовать сейчас")).to_be_disabled()
        await pw.expect(page.get_by_role("button", name="Опубликовать в очередь")).to_be_enabled()
        link = page.get_by_role("link", name="Открыть контрольную публикацию")
        await link.click()
        await pw.expect(
            page.get_by_role("heading", name="Контрольный пост · Английский")
        ).to_be_visible()
        await pw.expect(page.get_by_label("Текст контрольного поста")).to_be_visible()
        await pw.expect(
            page.get_by_role("button", name="Предпросмотр контрольного поста")
        ).to_be_visible()

        await page.clock.install()
        if scenario == "scheduled":
            scheduled = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
            await page.locator('input[type="datetime-local"]').fill(scheduled)
        await page.get_by_label("Текст контрольного поста").fill("Проверка первой отправки")
        await page.get_by_role("button", name="Предпросмотр контрольного поста").click()
        if scenario != "scheduled":
            await page.get_by_role("button", name="Согласовать и отправить сейчас").click()
            expected = (
                "Недостаточно средств. Пополните баланс площадки."
                if scenario == "payment-required"
                else "Результат отправки неизвестен. Откройте аккаунт"
            )
            await pw.expect(page.get_by_text(expected, exact=False)).to_be_visible()
            old_path = f"/api/v1/channels/control-routes/{dest['control_route_id']}/panel"
            prior = (await client.get(old_path)).json()
            if scenario == "payment-required":
                assert prior["approval"]["attempt_state"] == "absent"
                assert prior["approval"]["job_state"] == "succeeded"
            await page.get_by_role("button", name="Подготовить новый контрольный пост").click()
            await pw.expect(page.get_by_label("Текст контрольного поста")).to_be_visible()
            assert (await client.get(old_path)).json()["route"]["qualified_at"] is None
            if scenario == "lost-response":
                await page.get_by_label("Текст контрольного поста").fill("Проверка первой отправки")
                await page.get_by_role("button", name="Предпросмотр контрольного поста").click()
                await page.get_by_role("button", name="Согласовать и отправить сейчас").click()
                await pw.expect(
                    page.get_by_text("Введите другой текст.", exact=False)
                ).to_be_visible()
            assert sent == ["Проверка первой отправки"]
            return
        await page.get_by_role("button", name="Согласовать на выбранное время").click()
        await pw.expect(
            page.get_by_text("Пост запланирован. Отправка начнётся", exact=False)
        ).to_be_visible()
        endpoint = f"/api/v1/channels/control-routes/{dest['control_route_id']}/panel"
        panel = (await client.get(endpoint)).json()
        assert panel["approval"]["job_state"] == "queued"
        assert not sent
        polls = []

        async def observe(route: Any) -> None:
            polls.append(route.request.method)
            await route.fulfill(json=panel)

        await page.route("**" + endpoint, observe)
        panel["approval"]["attempt_state"] = "accepted"
        await page.clock.fast_forward(15001)
        await pw.expect(page.get_by_text("Площадка приняла пост.", exact=False)).to_be_visible()
        await pw.expect(page.get_by_text("Не удаляйте пост до подтверждения.")).to_be_visible()
        panel["approval"].update(attempt_state="published", job_state="succeeded")
        panel["route"]["qualified_at"] = panel["approval"]["scheduled_at"]
        await page.clock.fast_forward(15001)
        await pw.expect(
            page.get_by_text("Контрольный пост опубликован.", exact=True)
        ).to_be_visible()
        await pw.expect(
            page.get_by_text("Контрольная публикация подтверждена", exact=True)
        ).to_be_visible()
        await page.clock.fast_forward(60000)
        assert polls == ["GET", "GET"]


async def test_development_channel_checkbox_saves_one_platform_only(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    from test_development_release import prepare_channel_selection_draft
    from test_publication_targets import _platform

    client = release_client[0]
    for name, slug in (("Первая", "one"), ("Вторая", "two")):
        await _register(client, _platform(name, slug))
    await prepare_channel_selection_draft(client, database_sessions)
    async with _editor_page(client) as page:
        await page.get_by_role("button", name="Посты из внутренних источников", exact=True).click()
        await page.get_by_role("button", name="Открыть черновик", exact=True).click()
        first = page.get_by_role("checkbox", name="Первая · Английский", exact=True)
        second = page.get_by_role("checkbox", name="Вторая · Английский", exact=True)
        await pw.expect(first).to_be_checked()
        async with page.expect_response(
            lambda res: res.request.method == "PUT" and "/channels/" in res.url
        ) as saved:
            await first.uncheck()
        assert (await saved.value).status == 204
        await pw.expect(first).not_to_be_checked()
        await pw.expect(second).to_be_checked()
        await page.get_by_role("button", name="Назад к списку", exact=True).click()
        await page.get_by_role("button", name="Открыть черновик", exact=True).click()
        await pw.expect(first).not_to_be_checked()
        await pw.expect(second).to_be_checked()


async def test_viber_form_explains_where_to_copy_the_invite_and_token(
    editorial_client: AsyncClient,
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    async with _editor_page(editorial_client) as page:
        await page.goto(urljoin(str(editorial_client.base_url), "/manage/settings/platforms"))
        form = page.locator("#add-platform")
        await form.locator("summary").first.click()
        adapter = form.get_by_role("combobox", name="Адаптер")
        await pw.expect(adapter).to_be_visible()
        await adapter.select_option("viber")
        addresses = form.get_by_label("Ссылка-приглашение Viber", exact=True)
        await pw.expect(addresses).to_have_count(3)
        invite = "https://invite.viber.com/?g2=fixture1234"
        await addresses.first.fill(invite)
        await pw.expect(addresses.first).to_have_attribute(
            "placeholder", "https://invite.viber.com/?g2=…"
        )
        await pw.expect(addresses.first).to_have_accessible_description(
            "В сведениях о канале выберите «Ссылка на канал» → «Копировать ссылку». "
            "Адрес webhook приложение задаёт автоматически."
        )
        await form.get_by_text("Общие данные доступа", exact=True).click()
        token = form.get_by_label("Токен канала Viber", exact=True)
        await pw.expect(token).to_have_attribute("type", "password")
        await token.fill("fixture-token")
        await pw.expect(form.get_by_text("Инструменты разработчика", exact=False)).to_be_visible()
        await pw.expect(
            form.get_by_text("Введите название из заголовка", exact=False)
        ).to_be_visible()
        await form.get_by_label("Отдельный доступ для каждого языка").check()
        await form.get_by_text("Данные доступа для этого назначения", exact=True).first.click()
        await pw.expect(token.first).to_be_visible()
        await pw.expect(
            form.get_by_text("Инструменты разработчика", exact=False).first
        ).to_be_visible()
        await adapter.select_option("telegram")
        generic = form.get_by_label("Адрес аккаунта", exact=True).first
        await pw.expect(generic).to_have_value(invite)
        await pw.expect(generic).to_have_accessible_description("")
        await pw.expect(form.get_by_text("Копировать ссылку", exact=False)).to_have_count(0)


async def test_remove_platform_in_settings_requires_confirmation_and_handles_stale_card(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    payload = _platform("Тестовая площадка", "staging")
    target = await _register(client, payload)
    other = await _register(client, _platform("Рабочая площадка", "live"))
    async with _editor_page(client) as page:
        url = f"/manage/settings/platforms#platform-{target['id']}"
        await page.goto(urljoin(str(client.base_url), url))
        card = page.locator(f"#platform-{target['id']}")
        remove = card.get_by_role("button", name="Удалить площадку")
        await remove.wait_for()
        prompts = []

        async def cancel(dialog: Any) -> None:
            prompts.append(dialog.message)
            await dialog.dismiss()

        async def confirm(dialog: Any) -> None:
            await dialog.accept()

        page.once("dialog", cancel)
        await remove.click()
        await pw.expect(remove).to_be_enabled()
        assert "«Тестовая площадка»" in prompts[0]
        assert len((await client.get("/api/v1/channels")).json()) == 2
        edit = await client.put(
            f"/api/v1/channels/{target['id']}",
            json={**payload, "name": "Переименованная", "expected_version": target["version"]},
            headers=csrf(client),
        )
        assert edit.status_code == 200
        page.once("dialog", confirm)
        await remove.click()
        await pw.expect(card.get_by_role("alert")).to_contain_text("Площадка изменилась")
        await page.reload()
        page.once("dialog", confirm)
        await remove.click()
        await pw.expect(card).to_have_count(0)
        await pw.expect(page.locator(f"#platform-{other['id']}")).to_be_visible()
        assert "#platform-" not in page.url
        await page.reload()
        await pw.expect(page.locator(f"#platform-{other['id']}")).to_be_visible()
        assert (await client.get("/api/v1/channels")).json() == [other]


async def test_admin_saves_development_cover_and_sees_it_after_reload(
    image_editor: AsyncClient,
) -> None:
    from test_editorial_images import _jpeg

    async with _editor_page(image_editor) as page:
        await page.goto(str(image_editor.base_url.join("/manage/settings/cover")))
        await page.get_by_label("Обложка в формате JPEG до 1 МБ").set_input_files(
            {"name": "cover.jpg", "mimeType": "image/jpeg", "buffer": _jpeg()}
        )
        await page.get_by_role("button", name="Сохранить обложку").click()
        photo = page.get_by_role("img", name="Текущая обложка")
        await pw.expect(photo).to_have_js_property("naturalWidth", 64)
        await page.reload()
        await pw.expect(photo).to_have_js_property("naturalWidth", 64)
