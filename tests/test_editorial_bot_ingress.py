import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from test_publication_targets import Sessions
from test_security_api import (
    _AUTHOR_PASSWORD,
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    _TELEGRAM_USER,
    create_owner,
    csrf,
    login,
)

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
from aelev_media_engine.editorial_bot.ingress import (
    TelegramAnswer,
    TelegramUpdate,
    build_editorial_bot_router,
)
from aelev_media_engine.editorial_bot.models import TelegramInvitation
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.inbound_models import InboundEvent
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal, record_audit
from aelev_media_engine.security.models import Actor, SecurityAudit
from aelev_media_engine.sources.models import SourceRevision

pytestmark = pytest.mark.postgres
_WEBHOOK = "/webhooks/telegram-editorial"
_SOURCE_WEBHOOK = "/webhooks/telegram"
_INBOX = "/api/v1/content/inbox/telegram"
_ACCOUNTS = "/api/v1/telegram/accounts"
_ACTORS = "/api/v1/auth/actors"
_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
_SECRET = "editorial_fixture_secret"
_SOURCE_SECRET = "source_fixture_secret"
_TELEGRAM = {_SECRET_HEADER: _SECRET}
_SOURCE_TELEGRAM = {_SECRET_HEADER: _SOURCE_SECRET}
_BOT = "AELEVFixtureEditorialBot"
_EDITOR = _TELEGRAM_USER + 1
_CHANNEL = -1000123456789
_VISIBLE_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
_HOME_ACTIONS = {"Обзор", "Посты", "Медиаплан", "Личный кабинет", "Настройки"}


@pytest.fixture
def private_photo_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from test_editorial_images import ImageStorageFixture, _jpeg

    from aelev_media_engine import app
    from aelev_media_engine.editorial_bot import commands

    class Photos(ImageStorageFixture):
        async def get(self, key: str, size: int) -> bytes:
            return _jpeg()

    build = commands.build_command_handler

    def with_preview(*args: Any, **kwargs: Any) -> Any:
        return build(
            *args, **{**kwargs, "image_storage": Photos(), "bot_token": SecretStr("fixture")}
        )

    monkeypatch.setattr(app, "build_command_handler", with_preview)
    monkeypatch.setattr(commands, "send_private_preview", AsyncMock(return_value=1))


@pytest.fixture
async def editorial_bot_client(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch, unavailable_telegram_preview: None
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", _BOT)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://editor.test")
    monkeypatch.delenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", raising=False)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings.model_validate(
            {"telegram_webhook_secret": _SOURCE_SECRET}
        ),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        yield client


async def _actor(client: AsyncClient, name: str, role: str, telegram_id: int | None = None) -> UUID:
    response = await client.post(
        _ACTORS,
        headers=csrf(client),
        json={
            "login": name,
            "password": _AUTHOR_PASSWORD,
            "roles": [role],
            "telegram_user_id": telegram_id,
        },
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["actor_id"])


async def _invite(client: AsyncClient, actor_id: UUID) -> str:
    response = await client.post(f"{_ACCOUNTS}/{actor_id}/invitation", headers=csrf(client))
    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"
    url = urlsplit(str(response.json()["url"]))
    assert (url.scheme, url.hostname, url.path) == ("https", "t.me", f"/{_BOT}")
    assert datetime.fromisoformat(response.json()["expires_at"]) > utc_now()
    return parse_qs(url.query)["start"][0]


def _message(delivery: int, *, user_id: int = _EDITOR, **data: object) -> dict[str, object]:
    return {
        "update_id": delivery,
        "message": {
            "from": {"id": user_id, "is_bot": False},
            "chat": {"id": user_id, "type": "private"},
            **data,
        },
    }


def _bot_buttons(answer: dict[str, Any]) -> dict[str, Any]:
    return {
        button["text"]: button
        for row in answer.get("reply_markup", {}).get("inline_keyboard", [])
        for button in row
    }


def _assert_private_copy(answer: dict[str, Any]) -> None:
    for visible in (answer.get("text", ""), *_bot_buttons(answer)):
        assert not _VISIBLE_UUID.search(visible), visible
        assert not re.search(r"\bID\b", visible), visible


def _callback(delivery: int, data: str, *, user: int = _EDITOR) -> dict[str, object]:
    return {
        "update_id": delivery,
        "callback_query": {
            "id": f"callback-{delivery}",
            "from": {"id": user, "is_bot": False},
            "data": data,
            "message": {"message_id": 1000 + delivery, "chat": {"id": user, "type": "private"}},
        },
    }


def _button_payload(answer: dict[str, Any], label: str) -> str:
    buttons = _bot_buttons(answer)
    assert label in buttons, (label, list(buttons), answer.get("text"))
    data = buttons[label]["callback_data"]
    assert isinstance(data, str) and 1 <= len(data.encode()) <= 64
    return data


def _origin(published: datetime, *, message_id: int = 187) -> dict[str, object]:
    return {
        "type": "channel",
        "date": int(published.timestamp()),
        "chat": {"id": _CHANNEL, "type": "channel", "title": "Рынки", "username": "Markets"},
        "message_id": message_id,
    }


async def test_start_and_help_explain_how_to_connect_before_linking(
    editorial_bot_client: AsyncClient,
) -> None:
    for event_id, command in ((1, "/start"), (2, "/help")):
        response = await editorial_bot_client.post(
            _WEBHOOK, headers=_TELEGRAM, json=_message(event_id, text=command)
        )
        assert response.status_code == 200
        reply = response.json()
        _assert_private_copy(reply)
        assert reply["method"] == "sendMessage" and reply["chat_id"] == _EDITOR
        assert "откройте ссылку из приглашения" in reply["text"].casefold()
        assert "https://" not in reply["text"]

    duplicate = await editorial_bot_client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(1, text="/start")
    )
    assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}

    for update in (
        _message(3, text="Служебное сообщение"),
        _message(4, text="/help", forward_origin=_origin(utc_now())),
        _message(5, text="/start", chat={"id": -1, "type": "group"}),
    ):
        ignored = await editorial_bot_client.post(_WEBHOOK, headers=_TELEGRAM, json=update)
        assert ignored.status_code == 202 and ignored.json() == {"status": "accepted"}


async def test_signed_invitation_links_once_and_preserves_forward_origin(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    assert (await client.get(_INBOX)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor_id = await _actor(client, "editor", "editor")
    invite_path = f"{_ACCOUNTS}/{editor_id}/invitation"
    assert (await client.post(invite_path)).status_code == 403
    previous = await _invite(client, editor_id)
    token = await _invite(client, editor_id)
    assert token != previous
    async with database_sessions() as session:
        invitation = await session.get(TelegramInvitation, editor_id)
        assert (
            invitation is not None
            and invitation.token_digest == hashlib.sha256(token.encode()).digest()
        )

    published = utc_now().replace(microsecond=0) - timedelta(hours=2)
    origin = _origin(published)
    wrong_secret = await client.post(
        _WEBHOOK, headers=_SOURCE_TELEGRAM, json=_message(1, text=f"/start {token}")
    )
    assert wrong_secret.status_code == 401
    replaced = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(1, text=f"/start {previous}")
    )
    assert "недействительна" in replaced.json()["text"]
    for event in (
        _message(2, text=f"/start {token}", chat={"id": -1, "type": "group"}),
        _message(3, text=f"/start {token}", forward_origin=origin),
        _message(4, forward_origin=origin),
    ):
        ignored = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert ignored.status_code == 202 and ignored.json() == {"status": "accepted"}
    assert (await client.get(_INBOX)).json() == []

    replies = await asyncio.gather(
        *(
            client.post(_WEBHOOK, headers=_TELEGRAM, json=_message(event, text=f"/start {token}"))
            for event in (5, 5, 6)
        )
    )
    content = [response.json() for response in replies]
    assert {response.status_code for response in replies} == {200}
    assert {"status": "duplicate"} in content
    assert sum("Telegram подключён" in item.get("text", "") for item in content) == 1
    assert sum("недействительна" in item.get("text", "") for item in content) == 1
    assert token not in str(content)
    linked = next(item for item in content if "Telegram подключён" in item.get("text", ""))
    assert _HOME_ACTIONS <= _bot_buttons(linked).keys()
    for answer in content:
        _assert_private_copy(answer)
    async with database_sessions() as session:
        actor = await session.get_one(Actor, editor_id)
        assert actor.telegram_user_id == _EDITOR
        assert await session.get(TelegramInvitation, editor_id) is None
        audit_count = await session.scalar(
            select(func.count())
            .select_from(SecurityAudit)
            .where(SecurityAudit.subject_id == editor_id, SecurityAudit.action == "telegram.linked")
        )
        assert audit_count == 1

    replies = await asyncio.gather(
        *(
            client.post(
                _WEBHOOK,
                headers=_TELEGRAM,
                json=_message(event, forward_origin=origin, text="Не сохраняйте текст источника"),
            )
            for event in (7, 7, 8)
        )
    )
    assert sum(reply.json().get("status") == "duplicate" for reply in replies) == 1
    for forward in replies:
        answer = forward.json()
        _assert_private_copy(answer)
        if "text" in answer:
            assert "Написать свой комментарий" in _bot_buttons(answer)
    [first, second] = [reply.json()["text"] for reply in replies if "text" in reply.json()]
    assert first == second
    inbox = await client.get(_INBOX)
    assert inbox.status_code == 200 and "Не сохраняйте текст источника" not in inbox.text
    [post] = inbox.json()
    assert post["url"] == "https://t.me/markets/187" and post["source_name"] == "Рынки"
    assert post["status"] == "queued"
    assert datetime.fromisoformat(post["published_at"]) == published
    assert (await client.get(_INBOX, params={"without_draft": True})).json() == [post]

    draft_path = f"{_INBOX}/{post['id']}/draft"
    draft_request = {"language": "ru", "material_language": "en", "text": "Комментарий редактора"}
    draft = await client.post(draft_path, headers=csrf(client), json=draft_request)
    assert draft.status_code == 201, draft.text
    repeated = await client.post(draft_path, headers=csrf(client), json=draft_request)
    assert repeated.status_code == 201 and repeated.json()["id"] == draft.json()["id"]
    assert draft.json()["source_url"] == post["url"]
    assert draft.json()["published_at"] == post["published_at"]
    unlinked = await client.get(_INBOX, params={"without_draft": True, "include_total": True})
    assert unlinked.json() == [] and unlinked.headers["X-Total-Count"] == "0"
    board = await client.get(
        "/api/v1/content", params={"source_group": "external", "release_approved": False}
    )
    assert [item["id"] for item in board.json()] == [draft.json()["id"]]

    sources = "/api/v1/sources/external"
    candidate = await client.post(
        sources, headers=csrf(client), json={"url": "https://t.me/markets"}
    )
    assert candidate.status_code == 201, candidate.text
    source_id = UUID(candidate.json()["id"])
    channel_post = {
        "message_id": 25,
        "date": origin["date"],
        "text": "Текст",
        "chat": origin["chat"],
    }
    payload = {"update_id": 7, "channel_post": channel_post}
    assert (await client.post(_SOURCE_WEBHOOK, headers=_TELEGRAM, json=payload)).status_code == 401
    assert (
        await client.post(_SOURCE_WEBHOOK, headers=_SOURCE_TELEGRAM, json=payload)
    ).status_code == 202
    enabled = await client.put(
        f"{sources}/{source_id}/enabled", headers=csrf(client), json={"enabled": True}
    )
    assert enabled.status_code == 200, enabled.text
    second_post = await client.post(
        _SOURCE_WEBHOOK, headers=_SOURCE_TELEGRAM, json={**payload, "update_id": 8}
    )
    assert second_post.status_code == 202, second_post.text
    async with database_sessions() as session:
        assert await session.scalar(
            select(SourceRevision).where(SourceRevision.source_id == source_id)
        )
    saved_post = {**post, "draft_id": draft.json()["id"], "status": "ready"}
    assert (await client.get(_INBOX)).json() == [saved_post]

    old_origin = _origin(published - timedelta(days=14), message_id=188)
    stale = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(9, forward_origin=old_origin)
    )
    assert stale.status_code == 200, stale.text
    [expired, current] = (await client.get(_INBOX)).json()
    assert expired["status"] == "expired"
    assert current == saved_post
    forbidden = await client.post(
        f"{_INBOX}/{expired['id']}/draft", headers=csrf(client), json=draft_request
    )
    assert forbidden.status_code == 409, forbidden.text


async def test_forwarded_comment_uses_buttons_and_keeps_the_exact_original(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    published = utc_now().replace(microsecond=0) - timedelta(hours=1)

    async def deliver(event: dict[str, object]) -> dict[str, Any]:
        response = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        _assert_private_copy(answer)
        return answer

    confirmation = await deliver(_message(25, forward_origin=_origin(published)))
    body = await deliver(_callback(26, _button_payload(confirmation, "Написать свой комментарий")))
    assert "чем материал интересен читателям" in body["text"].casefold()
    typed = await deliver(_message(28, text="Проверьте, как автор сравнивает торговые стратегии."))
    language = await deliver(_callback(29, _button_payload(typed, "Русский")))
    draft = await deliver(_callback(30, _button_payload(language, "Сохранить и проверить")))
    assert "Комментарий сохранён" in draft["text"]
    assert "проверяем факты" in draft["text"]
    assert "Проверьте, как автор сравнивает торговые стратегии." in draft["text"]
    assert "Согласовать" not in _bot_buttons(draft)
    assert "Предпросмотр в Telegram" in _bot_buttons(draft)

    [saved] = (await client.get("/api/v1/content")).json()
    assert saved["kind"] == "external" and saved["source_url"] == "https://t.me/markets/187"
    assert datetime.fromisoformat(saved["published_at"]) == published
    material = await deliver(_callback(31, _button_payload(draft, "Язык и ссылка")))
    recognized = await deliver(_callback(32, _button_payload(material, "Английский")))
    material = await deliver(_callback(33, _button_payload(recognized, "Язык и ссылка")))
    languages = await deliver(_callback(34, _button_payload(material, "Языки выпуска")))
    updated = await deliver(_callback(35, _button_payload(languages, "✓ Русский")))
    assert {"Русский", "✓ Английский", "✓ Сербский латиницей"} <= _bot_buttons(updated).keys()
    selected = (await client.get(f"/api/v1/content/{saved['id']}")).json()["release_languages"]
    assert set(selected) == {"en", "sr-Latn"}


async def test_editors_share_forwarded_cards_but_cannot_share_callbacks(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "first-editor", "editor", _EDITOR)
    colleague = _EDITOR + 1
    colleague_id = await _actor(client, "second-editor", "editor", colleague)

    async def deliver(event: dict[str, object]) -> dict[str, Any]:
        response = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        _assert_private_copy(answer)
        return answer

    await deliver(_message(31, forward_origin=_origin(utc_now() - timedelta(hours=1))))
    posts = await deliver(_message(32, user_id=colleague, text="/posts"))
    inbox = await deliver(
        _callback(33, _button_payload(posts, "Посты из внешних источников"), user=colleague)
    )
    assert "Ручной разбор" not in _bot_buttons(inbox)
    forwards = await deliver(_callback(34, _button_payload(inbox, "Пересылки"), user=colleague))
    assert "Ручной разбор" not in _bot_buttons(forwards)
    [shared] = [label for label in _bot_buttons(forwards) if label.startswith("Рынки ·")]
    callback = _button_payload(forwards, shared)

    foreign = await deliver(_callback(35, callback))
    assert "устарела" in foreign["text"]
    assert "Открыть оригинал" not in _bot_buttons(foreign)

    card = await deliver(_callback(36, callback, user=colleague))
    assert "Рынки" in card["text"]
    assert _bot_buttons(card)["Открыть оригинал"]["url"] == "https://t.me/markets/187"
    assert "Написать свой комментарий" in _bot_buttons(card)

    retired = DialogAction("manual", None).sign(_SECRET.encode(), colleague_id)
    stale = await deliver(_callback(37, retired, user=colleague))
    assert "устарела" in stale["text"]


async def test_telegram_and_web_share_the_draft_review_session(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "first-editor", "editor", _EDITOR)
    created = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "ru", "title": "Обзор рынка", "text": "Текст черновика."},
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    draft_path = f"/api/v1/content/{draft_id}"
    presence_path = f"/api/v1/content/review-sessions?draft_id={draft_id}"
    workspace = str(uuid4())

    async def deliver(event: dict[str, object]) -> dict[str, Any]:
        response = await client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        return answer

    claimed = await client.put(
        f"{draft_path}/review-session", headers=csrf(client), json={"workspace_id": workspace}
    )
    assert claimed.json()["acquired"]
    listing = await deliver(_message(101, text="/drafts"))
    assert "🟠 В работе у owner" in listing["text"]
    [label] = [name for name in _bot_buttons(listing) if name.startswith("Обзор рынка")]
    draft_button = _button_payload(listing, label)
    busy = await deliver(_callback(103, draft_button))
    assert "Черновик в работе у owner" in busy["text"]
    assert "Изменить текст" not in _bot_buttons(busy)

    released = await client.delete(
        f"{draft_path}/review-session", headers=csrf(client), params={"workspace_id": workspace}
    )
    assert released.status_code == 204
    opened = await deliver(_callback(104, draft_button))
    [presence] = (await client.get(presence_path)).json()
    assert presence["editor"] == "first-editor"
    update = await client.patch(
        draft_path,
        headers=csrf(client),
        json={"language": "ru", "text": "Другая правка.", "version": 1},
    )
    assert update.status_code == 409
    await deliver(_callback(105, _button_payload(opened, "Завершить обзор")))
    assert (await client.get(presence_path)).json() == []


async def test_public_web_link_and_chat_forward_use_the_same_intake(
    editorial_bot_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aelev_media_engine.editorial import material_probe

    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    published = utc_now().replace(microsecond=0) - timedelta(hours=1)
    url = "https://t.me/markets/187"

    async def widget(address: str) -> str:
        assert address == f"{url}?embed=1"
        return (
            '<div data-post="markets/187"><div class="tgme_widget_message_text">'
            "Market analysts compared signals across several asset classes.</div>"
            f'<a class="tgme_widget_message_date" href="{url}">'
            f'<time datetime="{published.isoformat()}"></time></a></div>'
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", widget)
    submitted = await client.post(
        _INBOX, headers=csrf(client), json={"url": "https://t.me/s/Markets/187"}
    )
    assert submitted.status_code == 202, submitted.text
    item = submitted.json()
    assert item["status"] == "queued" and item["url"] == url
    received = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(71, forward_origin=_origin(published))
    )
    assert received.status_code == 200, received.text
    [current] = (await client.get(_INBOX)).json()
    assert current["id"] == item["id"]
    assert datetime.fromisoformat(current["published_at"]) == published


async def test_actor_change_and_expiry_revoke_invitations(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor_id = await _actor(client, "editor-expiry", "editor")
    invite_path = f"{_ACCOUNTS}/{actor_id}/invitation"
    token = await _invite(client, actor_id)
    taken = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(20, user_id=_TELEGRAM_USER, text=f"/start {token}"),
    )
    assert "уже подключён" in taken.json()["text"]
    async with database_sessions.begin() as session:
        invitation = await session.get_one(TelegramInvitation, actor_id)
        invitation.expires_at = utc_now() - timedelta(seconds=1)
    expired = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(21, text=f"/start {token}")
    )
    assert "недействительна" in expired.json()["text"]

    token = await _invite(client, actor_id)
    assert (await client.delete(invite_path, headers=csrf(client))).status_code == 204
    revoked = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(22, text=f"/start {token}")
    )
    assert "недействительна" in revoked.json()["text"]

    token = await _invite(client, actor_id)
    for roles in (["operator"], ["editor"]):
        changed = await client.patch(
            f"{_ACTORS}/{actor_id}", headers=csrf(client), json={"roles": roles}
        )
        assert changed.status_code == 200, changed.text
    obsolete = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(23, text=f"/start {token}")
    )
    assert "недействительна" in obsolete.json()["text"]
    async with database_sessions() as session:
        assert (await session.get_one(Actor, actor_id)).telegram_user_id is None

    author_telegram = _EDITOR + 1
    await _actor(client, "linked-operator", "operator", author_telegram)
    forwarded = await client.post(
        _WEBHOOK,
        headers=_TELEGRAM,
        json=_message(24, user_id=author_telegram, forward_origin=_origin(utc_now())),
    )
    assert forwarded.status_code == 200 and forwarded.json()["method"] == "sendMessage"
    await login(client, "linked-operator", _AUTHOR_PASSWORD)
    assert len((await client.get(_INBOX)).json()) == 1


async def test_private_command_and_webhook_event_commit_together(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    await create_owner(editorial_bot_client)
    invalid_reply = True

    async def handle(
        session: AsyncSession, principal: Principal, update: TelegramUpdate
    ) -> TelegramAnswer:
        assert principal.telegram_user_id == _TELEGRAM_USER and update.get("update_id") == 301
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=principal.actor_id,
            action="fixture.editorial_command",
            now=utc_now(),
        )
        if invalid_reply:
            return {"number": float("nan")}
        return {"method": "sendMessage", "chat_id": _TELEGRAM_USER, "text": "Команда выполнена."}

    app = FastAPI()
    app.include_router(
        build_editorial_bot_router(
            database_sessions,
            EditorialBotSettings(bot_username=_BOT, webhook_secret=SecretStr(_SECRET)),
            command_handler=handle,
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="https://editor.test"
    ) as client:
        data = _message(301, user_id=_TELEGRAM_USER, text="/plan")
        assert (await client.post(_WEBHOOK, headers=_TELEGRAM, json=data)).status_code == 500
        async with database_sessions() as session:
            assert await session.scalar(select(InboundEvent)) is None
            assert not await session.scalar(
                select(SecurityAudit).where(SecurityAudit.action == "fixture.editorial_command")
            )
        invalid_reply = False
        accepted = await client.post(_WEBHOOK, headers=_TELEGRAM, json=data)
        assert accepted.status_code == 200 and accepted.json()["text"] == "Команда выполнена."
        replay = await client.post(_WEBHOOK, headers=_TELEGRAM, json=data)
        assert replay.status_code == 200 and replay.json() == {"status": "duplicate"}
    async with database_sessions() as session:
        events = (await session.scalars(select(InboundEvent))).all()
        assert len(events) == 1 and events[0].provider == "telegram-editorial"
        audit_count = await session.scalar(
            select(func.count())
            .select_from(SecurityAudit)
            .where(SecurityAudit.action == "fixture.editorial_command")
        )
        assert audit_count == 1


async def test_editorial_bot_migration_keeps_existing_telegram_binding(
    postgres_schema: Settings,
) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0035_approval_without_routes")
    engine = create_engine(postgres_schema)
    actor_id = uuid4()
    try:
        sessions = create_sessions(engine)
        async with sessions.begin() as session:
            await session.execute(
                text("""
                    INSERT INTO actors (
                        id, login, password_hash, telegram_user_id, enabled, created_at
                    ) VALUES (:id, 'existing-editor', 'unused', :telegram_id, true, :created_at)
                """),
                {"id": actor_id, "telegram_id": _TELEGRAM_USER, "created_at": utc_now()},
            )
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        run_cli(postgres_schema, "alembic", "check")
        run_cli(postgres_schema, "alembic", "downgrade", "0035_approval_without_routes")
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        async with sessions() as session:
            assert (await session.get_one(Actor, actor_id)).telegram_user_id == _TELEGRAM_USER
    finally:
        await engine.dispose()
