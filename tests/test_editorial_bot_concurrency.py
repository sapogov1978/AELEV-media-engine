import asyncio
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _actor
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_publication_targets import Sessions, _approve_texts
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial_bot import commands
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule

pytestmark = pytest.mark.postgres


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
    for user in editors:
        drafts = await chat.type("/drafts", user=user)
        label = next(
            button["text"]
            for row in drafts["reply_markup"]["inline_keyboard"]
            for button in row
            if button["text"].startswith(title)
        )
        card = await chat.press(drafts, label, user=user)
        preview = await chat.press(card, "Подготовить выпуск", user=user)
        confirmations.append(chat.button_event(preview, "Согласовать выпуск", user=user))

    barrier = asyncio.Barrier(2)
    get_preview = commands.get_preview

    async def simultaneous_preview(*args, **kwargs):
        if kwargs.get("lock_for_release"):
            await barrier.wait()
            return await get_preview(*args, **kwargs)
        result = await get_preview(*args, **kwargs)
        await barrier.wait()
        return result

    # Оба предварительных чтения завершаются до запроса блокировки согласования.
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
