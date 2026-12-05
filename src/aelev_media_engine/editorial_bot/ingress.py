import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import cast

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial_bot.dialog_keys import dialog_button
from aelev_media_engine.editorial_bot.dialog_views import home
from aelev_media_engine.editorial_bot.dialog_views import reply as dialog_reply
from aelev_media_engine.editorial_bot.intake import accept_forwarded_post, build_intake_router
from aelev_media_engine.editorial_bot.linking import (
    accept_invitation,
    build_linking_router,
    invitation_token,
)
from aelev_media_engine.editorial_bot.menu import SECTIONS
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    acknowledge_callback,
    edit_private_card,
)
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound import (
    WebhookResponse,
    _auth_header,
    _configured_secret,
    _read_body,
    _store_event,
    _webhook_response,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import (
    MAX_TELEGRAM_USER_ID,
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    json_value,
    object_value,
)
from aelev_media_engine.worker import Clock

type TelegramUpdate = dict[str, JsonValue]
type TelegramAnswer = dict[str, JsonValue]
type CommandHandler = Callable[
    [AsyncSession, Principal, TelegramUpdate], Awaitable[TelegramAnswer | None]
]


@dataclass(frozen=True, slots=True)
class _PrivateContact:
    user_id: int
    message: dict[str, JsonValue] | None
    card_message_id: int | None


def _private_contact(update: TelegramUpdate) -> _PrivateContact | None:
    incoming = update.get("message")
    callback = update.get("callback_query")
    if isinstance(incoming, dict) and isinstance(callback, dict):
        return None
    if isinstance(incoming, dict):
        sender = incoming.get("from")
        chat_message = incoming
        editor_message = incoming
    elif isinstance(callback, dict):
        callback_message = callback.get("message")
        if not isinstance(callback_message, dict):
            return None
        sender = callback.get("from")
        chat_message = callback_message
        editor_message = None
    else:
        return None
    if not isinstance(sender, dict) or sender.get("is_bot") is not False:
        return None
    chat = chat_message.get("chat")
    user_id = sender.get("id")
    if (
        type(user_id) is not int
        or not 1 <= user_id <= MAX_TELEGRAM_USER_ID
        or not isinstance(chat, dict)
        or chat.get("type") != "private"
        or type(chat.get("id")) is not int
        or chat.get("id") != user_id
        or any(
            chat_message.get(field) is not None
            for field in ("sender_chat", "business_connection_id", "guest_query_id")
        )
    ):
        return None
    identifier = chat_message.get("message_id") if editor_message is None else None
    card_message_id = (
        identifier
        if type(identifier) is int and 0 < identifier <= 2**63 - 1 and chat_message.get("date") != 0
        else None
    )
    return _PrivateContact(user_id, editor_message, card_message_id)


async def _linked_editor(session: AsyncSession, user_id: int) -> Principal | None:
    actor = await session.scalar(
        select(Actor)
        .where(Actor.telegram_user_id == user_id, Actor.enabled)
        .with_for_update(read=True)
    )
    if actor is None:
        return None
    principal = await principal_for_actor(session, actor)
    try:
        authorize(principal, Action.MANAGE_PUBLICATIONS)
    except AuthorizationError:
        return None
    return principal


def _reply(chat_id: int, text: str) -> TelegramAnswer:
    return {"method": "sendMessage", "chat_id": chat_id, "text": text}


async def _handle_private_update(
    session: AsyncSession,
    update_id: int,
    update: TelegramUpdate,
    *,
    now: datetime,
    secret: bytes,
    command_handler: CommandHandler | None,
) -> TelegramAnswer | None:
    contact = _private_contact(update)
    if contact is None:
        return None
    message = contact.message or {}
    forwarded = message.get("forward_origin")
    text = message.get("text")
    token = invitation_token(text) if forwarded is None else None
    if token is not None:
        status = await accept_invitation(session, contact.user_id, token, now=now)
        linked = await _linked_editor(session, contact.user_id)
        if linked is None:
            return _reply(contact.user_id, status)
        menu = home(contact.user_id, partial(dialog_button, secret, linked.actor_id))
        menu["text"] = f"{status}\n\nВыберите раздел или перешлите материал в этот чат."
        return menu
    principal = await _linked_editor(session, contact.user_id)
    if principal is None:
        command = text.strip().partition(" ")[0].partition("@")[0] if isinstance(text, str) else ""
        opens_menu = command in ("/start", "/help", "/menu") or (
            command.startswith("/") and command[1:] in SECTIONS
        )
        if forwarded is None and opens_menu:
            return _reply(
                contact.user_id,
                "Для работы с ботом нужен доступ редактора. Откройте ссылку из приглашения "
                "и нажмите Start. За новым приглашением обратитесь к администратору.",
            )
        return None
    if forwarded is not None:
        post = await accept_forwarded_post(session, principal, update_id, forwarded, now=now)
        if post is None:
            return _reply(contact.user_id, "Не удалось определить источник пересылки.")
        button = partial(dialog_button, secret, principal.actor_id)
        rows = [[button("Входящие", "incoming")]]
        if post.url is None:
            return dialog_reply(
                contact.user_id, "Пересылка сохранена. Нужна ссылка на оригинал.", rows
            )
        return dialog_reply(
            contact.user_id,
            "Пересылка сохранена.",
            [[button("Добавить комментарий", "commentf", post.id)], *rows],
        )
    return None if command_handler is None else await command_handler(session, principal, update)


def build_editorial_bot_router(
    sessions: async_sessionmaker[AsyncSession],
    settings: EditorialBotSettings,
    *,
    max_body_bytes: int = 1_048_576,
    command_handler: CommandHandler | None = None,
    image_storage: ImageStorage | None = None,
    bot_token: SecretStr | None = None,
    clock: Clock = utc_now,
) -> APIRouter:
    router = APIRouter()
    router.include_router(build_linking_router(sessions, settings, clock=clock))
    router.include_router(build_intake_router(sessions, clock=clock, image_storage=image_storage))

    @router.post(
        "/webhooks/telegram-editorial",
        tags=["webhooks"],
        status_code=202,
        response_model=WebhookResponse,
        responses={200: {"description": "Ответ бота или повтор события"}},
        summary="Принять событие бота редакции",
    )
    async def telegram_editorial(
        request: Request, response: Response
    ) -> WebhookResponse | JSONResponse:
        secret = _configured_secret(settings.webhook_secret)
        supplied = _auth_header(request, "X-Telegram-Bot-Api-Secret-Token")
        if not hmac.compare_digest(supplied.encode("utf-8"), secret):
            raise HTTPException(401, "Подлинность запроса не подтверждена")
        body = await _read_body(request, max_body_bytes)
        try:
            update = cast(TelegramUpdate, object_value(json_value(body)))
        except SourceAdapterError:
            raise HTTPException(400, "Некорректное событие Telegram") from None
        update_id = update.get("update_id")
        if type(update_id) is not int or not 1 <= update_id <= 2**63 - 1:
            raise HTTPException(400, "Некорректный идентификатор события Telegram")

        answer: TelegramAnswer | None = None
        reply: JSONResponse | None = None

        async def apply(session: AsyncSession, _name: str, _body: bytes, now: datetime) -> None:
            nonlocal answer, reply
            answer = await _handle_private_update(
                session, update_id, update, now=now, secret=secret, command_handler=command_handler
            )
            if answer is not None:
                reply = JSONResponse(answer)

        accepted = await _store_event(
            sessions, "telegram-editorial", str(update_id), "update", body, clock(), apply
        )
        callback = update.get("callback_query")
        contact = _private_contact(update)
        if bot_token is not None and isinstance(callback, dict) and contact is not None:
            callback_id = callback.get("id")
            if isinstance(callback_id, str):
                try:
                    await acknowledge_callback(bot_token, callback_id)
                except EditorialBotTransportError:
                    pass
                if contact.card_message_id is not None and answer is not None:
                    try:
                        await edit_private_card(
                            bot_token, contact.user_id, contact.card_message_id, answer
                        )
                    except EditorialBotTransportError:
                        pass
                    else:
                        return JSONResponse({"status": "accepted"})
        return reply if reply is not None else _webhook_response(accepted, response)

    return router
