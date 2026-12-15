import asyncio
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _actor
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_bot_ingress import private_photo_preview as private_photo_preview
from test_publication_targets import Sessions, _approve_texts, _choose, _platform, _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial_bot import commands
from aelev_media_engine.publication.approval import get_preview, set_selection
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.publication.schemas import PublicationPreview

pytestmark = pytest.mark.postgres


@pytest.mark.usefixtures("private_photo_preview")
async def test_two_editors_can_approve_the_same_draft_concurrently(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editors = (_EDITOR, _EDITOR + 1)
    for index, user in enumerate(editors, start=1):
        await _actor(client, f"editor-{index}", "editor", user)

    title = "Совместное согласование"
    draft = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "ru", "title": title, "text": "Проверяем выпуск подготовленного поста."},
    )
    assert draft.status_code == 201, draft.text
    draft_id = UUID(draft.json()["id"])
    await _approve_texts(client, database_sessions, str(draft_id))

    chat = EditorChat(client)
    confirmations = []
    for index, user in enumerate(editors):
        listing = await chat.type("/drafts", user=user)
        label = listing["reply_markup"]["inline_keyboard"][0][0]["text"]
        assert label.startswith(title)
        card = await chat.press(listing, label, user=user)
        preview = await chat.press(card, "Подготовить выпуск", user=user)
        confirmations.append(chat.button_event(preview, "Опубликовать в очередь", user=user))
        if index == 0:
            second = editors[1]
            busy_list = await chat.type("/drafts", user=second)
            assert "В работе у editor-1" in busy_list["text"]
            second_label = busy_list["reply_markup"]["inline_keyboard"][0][0]["text"]
            busy = await chat.press(busy_list, second_label, user=second)
            assert "Черновик в работе у editor-1" in busy["text"]
        await chat.press(preview, "Завершить обзор", user=user)

    barrier = asyncio.Barrier(2)

    async def simultaneous_preview(*args: Any, **kwargs: Any) -> PublicationPreview:
        if kwargs.get("lock_for_release"):
            await barrier.wait()
            return await get_preview(*args, **kwargs)
        result = await get_preview(*args, **kwargs)
        await barrier.wait()
        return result

    # После завершения обзоров кнопки всё ещё могут прийти одновременно.
    monkeypatch.setattr(commands, "get_preview", simultaneous_preview)
    async with asyncio.timeout(10):
        answers = await asyncio.gather(*(chat.deliver(event) for event in confirmations))
    assert sum("Пост в очереди" in answer["text"] for answer in answers) >= 1
    assert all(
        "Пост в очереди" in answer["text"] or "устарела" in answer["text"] for answer in answers
    )

    async with database_sessions() as session:
        approvals = await session.scalar(
            select(func.count())
            .select_from(PublicationApproval)
            .where(PublicationApproval.draft_id == draft_id)
        )
        schedule = await session.get(PublicationSchedule, draft_id)
        assert approvals == 1 and schedule is not None
        assert schedule.scheduled_at is not None


async def test_concurrent_platform_toggles_preserve_the_first_choice(
    editorial_bot_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor-one", "editor", _EDITOR)
    await _actor(client, "editor-two", "editor", _EDITOR + 1)
    for name in ("base", "first", "second"):
        await _register(client, _platform(name, name))
    draft = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "ru", "title": "Выбор площадок", "text": "Проверяем выбор редакторов."},
    )
    assert draft.status_code == 201, draft.text
    draft_id = draft.json()["id"]
    first_selection = await _choose(client, draft_id, 0, ["base"])

    chat = EditorChat(client)
    toggles = []
    for user, platform in ((_EDITOR, "first"), (_EDITOR + 1, "second")):
        drafts = await chat.type("/drafts", user=user)
        label = drafts["reply_markup"]["inline_keyboard"][0][0]["text"]
        card = await chat.press(drafts, label, user=user)
        preview = await chat.press(card, "Подготовить выпуск", user=user)
        platforms = await chat.press(preview, "Выбрать площадки", user=user)
        toggles.append(chat.button_event(platforms, platform, user=user))
        await chat.press(preview, "Завершить обзор", user=user)

    barrier = asyncio.Barrier(2)

    async def simultaneous_selection(*args: Any, **kwargs: Any) -> PublicationPreview:
        await barrier.wait()
        return await set_selection(*args, **kwargs)

    # Оба редактора получают прежний выбор до записи первого изменения.
    monkeypatch.setattr(commands, "set_selection", simultaneous_selection)
    async with asyncio.timeout(10):
        answers = await asyncio.gather(*(chat.deliver(event) for event in toggles))
    assert sum("Выбор площадок изменился" in answer["text"] for answer in answers) == 1
    assert sum("Площадки выпуска" in answer["text"] for answer in answers) == 1

    current = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert current["selection_version"] == first_selection["selection_version"] + 1
    assert set(current["selected_platform_names"]) in ({"base", "first"}, {"base", "second"})
