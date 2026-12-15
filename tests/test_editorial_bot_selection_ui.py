from typing import Any

import pytest
from httpx import AsyncClient
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _actor, _bot_buttons
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_bot_ingress import private_photo_preview as private_photo_preview
from test_publication_targets import Sessions, _approve_texts, _new_draft, _platform, _register
from test_security_api import _AUTHOR_PASSWORD, _OWNER_PASSWORD, create_owner, login

pytestmark = pytest.mark.postgres


async def _open_draft(client: AsyncClient) -> tuple[EditorChat, str, dict[str, Any]]:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    draft_id = await _new_draft(client, "Пост о проверке рыночных сигналов.")
    chat = EditorChat(client)
    drafts = await chat.type("/drafts")
    title = next(label for label in _bot_buttons(drafts) if label.startswith("Заголовок"))
    card = await chat.press(drafts, title)
    return chat, draft_id, card


async def test_tag_buttons_preserve_choices_across_pages_and_reject_stale_buttons(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    chat, draft_id, card = await _open_draft(client)
    draft_url = f"/api/v1/content/{draft_id}"
    initial = (await client.get(draft_url)).json()
    tags = await chat.press(card, "Теги")
    first = await chat.press(tags, "#AI")
    assert "✓ #AI" in _bot_buttons(first)
    assert "Сохранить теги" not in _bot_buttons(first)
    stale = await chat.press(tags, "Сохранить теги")
    assert "устарела" in stale["text"].casefold()

    second = await chat.press(first, "#Engineering")
    next_page = await chat.press(second, "Далее")
    assert "#AI #Engineering" in next_page["text"]
    first_page = await chat.press(next_page, "Назад")
    assert {"✓ #AI", "✓ #Engineering"} <= _bot_buttons(first_page).keys()
    save = chat.button_event(first_page, "Сохранить теги")
    saved_card = await chat.deliver(save)
    assert "Теги сохранены" in saved_card["text"]
    assert await chat.deliver(save) == {"status": "duplicate"}
    saved = (await client.get(draft_url)).json()
    assert saved["tags"] == ["#AI", "#Engineering"]
    assert saved["version"] == initial["version"] + 1


async def test_tag_buttons_limit_selection_to_five_and_allow_replacement(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    chat, draft_id, card = await _open_draft(client)
    view = await chat.press(card, "Теги")
    choices = [name for name in _bot_buttons(view) if name.startswith("#")]
    assert len(choices) == 6
    for name in choices[:5]:
        view = await chat.press(view, name)
    assert choices[5] not in _bot_buttons(view)
    assert "Сохранить теги" in _bot_buttons(view)
    view = await chat.press(view, f"✓ {choices[0]}")
    assert "Сохранить теги" in _bot_buttons(view)
    view = await chat.press(view, choices[5])
    saved = await chat.press(view, "Сохранить теги")
    assert "Теги сохранены" in saved["text"]
    assert (await client.get(f"/api/v1/content/{draft_id}")).json()["tags"] == choices[1:]


@pytest.mark.usefixtures("private_photo_preview")
async def test_platform_buttons_toggle_current_selection_and_allow_an_empty_queue(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    chat, draft_id, card = await _open_draft(client)
    await login(client, "editor", _AUTHOR_PASSWORD)
    await _approve_texts(client, database_sessions, draft_id)
    preview_url = f"/api/v1/approvals/{draft_id}"
    release = await chat.press(card, "Подготовить выпуск")
    empty = await chat.press(release, "Выбрать площадки")
    assert "ещё не подключены" in empty["text"]
    assert "Опубликовать в очередь" in _bot_buttons(await chat.press(empty, "К предпросмотру"))

    await _register(client, _platform("Исследования", "research"))
    await _register(client, _platform("Обновления", "updates"))
    selector = await chat.press(release, "Выбрать площадки")
    initial_version = (await client.get(preview_url)).json()["selection_version"]
    first = await chat.press(selector, "Исследования")
    assert "✓ Исследования" in _bot_buttons(first)
    stale = await chat.press(selector, "Обновления")
    assert "устарела" in stale["text"].casefold()
    stored = (await client.get(preview_url)).json()
    assert stored["selection_version"] == initial_version + 1
    assert stored["selected_platform_names"] == ["Исследования"]

    both = await chat.press(first, "Обновления")
    assert {"✓ Исследования", "✓ Обновления"} <= _bot_buttons(both).keys()
    last = await chat.press(both, "✓ Исследования")
    cleared = await chat.press(last, "✓ Обновления")
    assert {"Исследования", "Обновления"} <= _bot_buttons(cleared).keys()
    review = await chat.press(cleared, "К предпросмотру")
    queued = await chat.press(review, "Опубликовать в очередь")
    assert "Пост в очереди" in queued["text"]
    approval = (await client.get(preview_url)).json()
    assert approval["selection_version"] == initial_version + 4
    assert approval["selected_platform_names"] == [] and approval["approval"]["targets"] == []
