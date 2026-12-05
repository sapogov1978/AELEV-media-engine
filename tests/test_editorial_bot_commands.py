from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from test_editorial_bot_ingress import (
    _EDITOR,
    _TELEGRAM,
    _WEBHOOK,
    _actor,
    _message,
)
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_publication_targets import Sessions, _approve_texts
from test_security_api import _OWNER_PASSWORD, create_owner, login

from aelev_media_engine.editorial.review import record_fact_check
from aelev_media_engine.editorial.review_models import CheckVerdict
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres


def _button(answer: dict[str, Any], prefix: str) -> str:
    for row in answer["reply_markup"]["inline_keyboard"]:
        for button in row:
            data = str(button["callback_data"])
            if data.split(".", 1)[0].split("-", 1)[0] == prefix:
                assert len(data.encode("utf-8")) <= 64
                return data
    raise AssertionError(f"Нет команды {prefix}")


def _callback(delivery: int, data: str, *, user: int = _EDITOR) -> dict[str, object]:
    return {
        "update_id": delivery,
        "callback_query": {
            "id": f"callback-{delivery}",
            "from": {"id": user, "is_bot": False},
            "data": data,
            "message": {"chat": {"id": user, "type": "private"}},
        },
    }


async def test_bot_review_requires_current_preview_and_preserves_empty_queue(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    await _actor(client, "editor-two", "editor", _EDITOR + 1)
    await _actor(client, "author", "author", _EDITOR + 2)
    event = _message(61, text="/new ru Порядок выпуска\nРедактор готовит расписание.")
    created = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
    assert created.status_code == 200
    draft_id = created.json()["text"].rsplit(" ", 1)[-1]
    repeated = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
    assert repeated.json() == {"status": "duplicate"}
    denied = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(62, user_id=_EDITOR + 2, text="/new ru Нет доступа\nТекст."),
    )
    assert denied.status_code == 202
    draft_details = (await client.get(f"/api/v1/content/{draft_id}")).json()
    async with database_sessions.begin() as session:
        await record_fact_check(
            session,
            draft_id=UUID(draft_id),
            revision_id=UUID(draft_details["revisions"][0]["id"]),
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
    response = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(63, text=f"/review {draft_id}")
    )
    assert "Редактор готовит расписание." in response.json()["text"]
    assert "Проверьте график выпуска. · warning" in response.json()["text"]
    assert _button(response.json(), "o")
    reject = _button(response.json(), "n")
    foreign = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_callback(64, reject, user=_EDITOR + 1)
    )
    assert "Предпросмотр изменился" in foreign.json()["text"]
    reason_request = await client.post(_WEBHOOK, headers=_TELEGRAM, json=_callback(65, reject))
    assert reason_request.json()["reply_markup"] == {"force_reply": True}
    prompt = reason_request.json()["text"]
    reason = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(
            66,
            text="Уточняем срок.",
            reply_to_message={"text": prompt},
        ),
    )
    assert "Решение сохранено" in reason.json()["text"]
    stale = await client.post(_WEBHOOK, headers=_TELEGRAM, json=_callback(67, reject))
    assert "Предпросмотр изменился" in stale.json()["text"]

    edited = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(
            68,
            text=f"/edit {draft_id} 1 ru Порядок выпуска\nУточнили срок.",
        ),
    )
    assert "Версия 2" in edited.json()["text"]
    await _approve_texts(client, database_sessions, draft_id)
    scheduled = utc_now().replace(microsecond=0) + timedelta(hours=1)
    rendered = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(69, text=f"/publish {draft_id} {scheduled.isoformat()}"),
    )
    assert "Площадки: пока нет" in rendered.json()["text"]
    publish = _button(rendered.json(), "p")
    approved = await client.post(_WEBHOOK, headers=_TELEGRAM, json=_callback(70, publish))
    assert "Пост в очереди" in approved.json()["text"]
    preview = await client.get(f"/api/v1/approvals/{draft_id}")
    assert preview.json()["approval"]["current"] is True
    assert preview.json()["selected_platform_names"] == []
    assert preview.json()["approval"]["targets"] == []
    schedule = await client.get(f"/api/v1/distribution/{draft_id}/schedule")
    assert datetime.fromisoformat(schedule.json()["scheduled_at"]) == scheduled
