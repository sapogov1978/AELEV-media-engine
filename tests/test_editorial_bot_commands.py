from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from test_editorial_bot_ingress import (
    _EDITOR,
    _HOME_ACTIONS,
    _TELEGRAM,
    _VISIBLE_UUID,
    _WEBHOOK,
    _actor,
    _assert_private_copy,
    _bot_buttons,
    _button_payload,
    _callback,
    _message,
)
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_translation import _record_passed
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, _TELEGRAM_USER, create_owner, csrf, login

from aelev_media_engine.editorial.review import record_fact_check
from aelev_media_engine.editorial.review_models import CheckVerdict
from aelev_media_engine.editorial_bot.menu import SECTIONS
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres


class EditorChat:
    def __init__(self, client: AsyncClient) -> None:
        self.client = client
        self.updates = count(61)

    async def deliver(self, event: dict[str, object], status: int = 200) -> dict[str, Any]:
        response = await self.client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert response.status_code == status, response.text
        answer: dict[str, Any] = response.json()
        _assert_private_copy(answer)
        return answer

    async def type(self, text: str, *, user: int = _EDITOR, **fields: object) -> dict[str, Any]:
        assert not _VISIBLE_UUID.search(text)
        return await self.deliver(_message(next(self.updates), user_id=user, text=text, **fields))

    def button_event(
        self, answer: dict[str, Any], label: str, *, user: int = _EDITOR
    ) -> dict[str, object]:
        return _callback(next(self.updates), _button_payload(answer, label), user=user)

    async def press(
        self, answer: dict[str, Any], label: str, *, user: int = _EDITOR, status: int = 200
    ) -> dict[str, Any]:
        return await self.deliver(self.button_event(answer, label, user=user), status)


async def test_native_menu_opens_the_top_level_sections(editorial_bot_client: AsyncClient) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    chat = EditorChat(client)
    web_sections = {
        "internal_sources": "internal-sources",
        "external_sources": "external-sources",
        "platforms": "platforms",
        "tags": "tags",
        "reports": "reports",
        "users": "users",
    }
    for command, page in web_sections.items():
        answer = await chat.type(f"/{command}", user=_TELEGRAM_USER)
        assert answer["text"] == SECTIONS[command].title
        urls = [
            button["url"]
            for row in answer["reply_markup"]["inline_keyboard"]
            for button in row
            if "url" in button
        ]
        assert f"https://editor.test/manage/{page}" in urls
        assert (await client.get(urls[0])).status_code == 200
    assert set(SECTIONS) == {*web_sections, "posts", "approvals", "distribution"}

    assert "Недостаточно полномочий" in (await chat.type("/users"))["text"]
    assert "приглашения" in (await chat.type("/platforms", user=_EDITOR + 1))["text"]
    posts = await chat.type("/posts")
    assert {"Новый пост", "Черновики", "Входящие"} <= _bot_buttons(posts).keys()
    assert "Согласование выпуска" in (await chat.type("/approvals"))["text"]
    assert "Медиаплан" in (await chat.type("/distribution"))["text"]


async def _stage_warning(sessions: Sessions, draft_id: str, revision_id: str) -> None:
    async with sessions.begin() as session:
        await record_fact_check(
            session,
            draft_id=UUID(draft_id),
            revision_id=UUID(revision_id),
            verdict=CheckVerdict.WARNING,
            findings=[
                {
                    "assertion": "Проверьте график выпуска.",
                    "verdict": CheckVerdict.WARNING,
                    "note": "Требует проверки редактором.",
                    "evidence_urls": [],
                }
            ],
        )


async def test_linked_editor_creates_and_schedules_a_post_from_buttons(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    await _actor(client, "editor-two", "editor", _EDITOR + 1)
    await _actor(client, "author", "author", _EDITOR + 2)
    chat = EditorChat(client)

    home = await chat.type("/start")
    assert _HOME_ACTIONS <= _bot_buttons(home).keys()
    await chat.type("/help")
    foreign = await chat.press(home, "Новый пост", user=_EDITOR + 1)
    assert "устарела" in foreign["text"]
    denied = await chat.press(home, "Новый пост", user=_EDITOR + 2, status=202)
    assert denied == {"status": "accepted"}

    title_step = await chat.press(home, "Новый пост")
    assert "заголовок" in title_step["text"].casefold()
    name = await chat.type("Порядок выпуска")
    stale_title = await chat.press(title_step, "Без заголовка")
    assert "изменился" in stale_title["text"] or "устарела" in stale_title["text"]
    body_step = await chat.press(name, "Далее")
    assert "текст" in body_step["text"].casefold()
    body = await chat.type("Редактор готовит расписание и проверяет время выхода нового поста.")
    selected_language = await chat.press(body, "Русский")
    save_event = chat.button_event(selected_language, "Сохранить черновик")
    created = await chat.deliver(save_event)
    assert await chat.deliver(save_event) == {"status": "duplicate"}
    assert "Порядок выпуска" in created["text"]

    [saved] = (await client.get("/api/v1/content")).json()
    draft_id = saved["id"]
    assert saved["language"] == "ru" and saved["title"] == "Порядок выпуска"
    draft_url = f"/api/v1/content/{draft_id}"
    details = (await client.get(draft_url)).json()
    await _stage_warning(database_sessions, draft_id, details["revisions"][0]["id"])

    review = await chat.press(created, "Тексты и факты")
    assert "Редактор готовит расписание" in review["text"]
    assert "Проверьте график выпуска." in review["text"]
    assert "Утвердить с обоснованием" in _bot_buttons(review)
    reject = "Вернуть на доработку"
    foreign_review = await chat.press(review, reject, user=_EDITOR + 1)
    assert "устарела" in foreign_review["text"]
    prompt = await chat.press(review, reject)
    assert "причину" in prompt["text"].casefold()
    review_url = f"{draft_url}/review"
    reason_preview = await chat.type("Уточняем срок.", reply_to_message={"text": prompt["text"]})
    assert "Уточняем срок." in reason_preview["text"]
    assert (await client.get(review_url)).json()["original_decision"] is None
    rejected = await chat.press(reason_preview, "Сохранить")
    assert "доработку" in rejected["text"]
    stale = await chat.press(review, reject)
    assert "устарела" in stale["text"]
    rejected_review = (await client.get(review_url)).json()
    assert rejected_review["original_decision"]["decision"] == "rejected"
    assert rejected_review["original_decision"]["reason"] == "Уточняем срок."

    edit = await chat.press(rejected, "Изменить текст")
    edit_title = await chat.press(edit, "Русский")
    await chat.press(edit_title, "Далее")
    revised_body = await chat.type("Уточнили срок выпуска. Редакция подготовила новый план.")
    edited = await chat.press(revised_body, "Сохранить черновик")
    details = (await client.get(draft_url)).json()
    assert details["revisions"][0]["text"].startswith("Уточнили срок выпуска.")
    await _stage_warning(database_sessions, draft_id, details["revisions"][0]["id"])

    revised_review = await chat.press(edited, "Тексты и факты")
    reason = await chat.press(revised_review, "Утвердить с обоснованием")
    acceptance_preview = await chat.type(
        "Сверили время с планом редакции.", reply_to_message={"text": reason["text"]}
    )
    original_accepted = await chat.press(acceptance_preview, "Сохранить")
    assert "готовим" in original_accepted["text"].casefold()
    assert (await client.get(review_url)).json()["original_decision"]["decision"] == "accepted"

    # Состояние переводов и проверки поступает из фона. Решения остаются в сценарии бота.
    for language, localized_text in (
        ("en", "We adjusted the release time."),
        ("sr-Latn", "Uskladili smo vreme objavljivanja."),
    ):
        details = (await client.get(draft_url)).json()
        localized = await client.patch(
            draft_url,
            headers=csrf(client),
            json={
                "version": details["version"],
                "language": language,
                "title": f"Plan {language}",
                "text": localized_text,
            },
        )
        assert localized.status_code == 200, localized.text
        revision = next(
            item for item in localized.json()["revisions"] if item["language"] == language
        )
        await _record_passed(database_sessions, UUID(draft_id), UUID(revision["id"]))

    localized_review = await chat.press(original_accepted, "Тексты и факты")
    assert "We adjusted the release time." in localized_review["text"]
    assert "Uskladili smo vreme objavljivanja." in localized_review["text"]
    localized_prompt = await chat.press(localized_review, "Утвердить с обоснованием")
    localized_acceptance = await chat.type(
        "Предупреждение относится к проверенному сроку.",
        reply_to_message={"text": localized_prompt["text"]},
    )
    all_accepted = await chat.press(localized_acceptance, "Сохранить")
    assert "Тексты утверждены" in all_accepted["text"]
    final_review = (await client.get(review_url)).json()
    assert final_review["stage"] == "localized"
    assert final_review["decision"]["decision"] == "accepted"
    assert final_review["decision"]["reason"] == "Предупреждение относится к проверенному сроку."

    rendered = await chat.press(all_accepted, "Подготовить выпуск")
    assert "площадки" in rendered["text"].casefold()
    await chat.press(rendered, "Выбрать время")
    local = (utc_now().astimezone(ZoneInfo("Europe/Belgrade")) + timedelta(days=2)).replace(
        hour=12, minute=30, second=0, microsecond=0
    )
    scheduled = local.astimezone(UTC)
    scheduled_preview = await chat.type(local.strftime("%d.%m.%Y %H:%M"))
    assert f"{local:%d.%m.%Y в %H:%M}" in scheduled_preview["text"]
    assert "Уточнили срок выпуска." in scheduled_preview["text"]
    publish = chat.button_event(scheduled_preview, "Согласовать выпуск")
    approved = await chat.deliver(publish)
    assert "Пост в очереди" in approved["text"]
    assert await chat.deliver(publish) == {"status": "duplicate"}
    preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert preview["approval"]["current"] is True
    assert preview["selected_platform_names"] == []
    assert preview["approval"]["targets"] == []
    schedule = (await client.get(f"/api/v1/distribution/{draft_id}/schedule")).json()
    assert datetime.fromisoformat(schedule["scheduled_at"]) == scheduled


async def test_draft_search_accepts_another_query_after_no_matches(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    titles = ("Порядок публикации исследований", "Календарь переводов")
    for title in titles:
        saved = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={"language": "ru", "title": title, "text": "Редакция проверяет план работы."},
        )
        assert saved.status_code == 201, saved.text

    chat = EditorChat(client)
    home = await chat.type("/start")
    listing = await chat.press(home, "Черновики")
    search = await chat.press(listing, "Найти черновик")
    assert "часть заголовка" in search["text"]

    empty = await chat.type("несуществующий итог")
    assert "нет черновиков" in empty["text"]
    assert "Найти черновик" in _bot_buttons(empty)
    assert all(title not in empty["text"] for title in titles)

    results = await chat.type("публикации")
    assert titles[0] in results["text"] and titles[1] not in results["text"]
    [match] = [label for label in _bot_buttons(results) if label.startswith(titles[0])]
    opened = await chat.press(results, match)
    assert titles[0] in opened["text"]
    assert "Изменить текст" in _bot_buttons(opened)
