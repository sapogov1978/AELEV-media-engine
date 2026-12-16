import hmac
from collections.abc import Awaitable, Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial_bot.dialog_keys import dialog_button
from aelev_media_engine.editorial_bot.dialog_views import forwarded_card, home
from aelev_media_engine.editorial_bot.dialog_views import reply as dialog_reply
from aelev_media_engine.editorial_bot.forward_preparation import (
    FORWARD_PREPARATION_KIND,
    enqueue_forward_preparation,
    read_forward_preparation,
)
from aelev_media_engine.editorial_bot.intake import (
    accept_forwarded_post,
    build_intake_router,
    find_forwarded_draft,
)
from aelev_media_engine.editorial_bot.linking import (
    ACCESS_REQUEST_CALLBACK,
    accept_invitation,
    build_linking_router,
    invitation_token,
    request_telegram_access,
)
from aelev_media_engine.editorial_bot.menu import COMMANDS, PrivateMenus, visible_sections
from aelev_media_engine.editorial_bot.models import EditorialBotInput, ForwardedPost
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    acknowledge_callback,
    edit_private_card,
    send_private_notice,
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
from aelev_media_engine.publication.automatic_schedule import dispatch_publication_now
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_worker import (
    CONTROL_DELIVERY_KIND,
    dispatch_control_now,
)
from aelev_media_engine.security.access import (
    MAX_TELEGRAM_USER_ID,
    Action,
    AuthorizationError,
    Principal,
    authorize,
    permits,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    json_value,
    object_value,
)
from aelev_media_engine.worker import Clock, JobHandler, run_batch

type TelegramUpdate = dict[str, JsonValue]
type TelegramAnswer = dict[str, JsonValue]
type CommandHandler = Callable[
    [AsyncSession, Principal, TelegramUpdate], Awaitable[TelegramAnswer | None]
]
CONTROL_NOW = "editorial_bot.control_now"
URGENT_APPROVAL = "editorial_bot.urgent_approval"


@dataclass(frozen=True, slots=True)
class _ForwardReceipt:
    post_id: UUID
    answer: TelegramAnswer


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


async def _linked_operator(
    session: AsyncSession, user_id: int, *, lock: bool = True
) -> Principal | None:
    query = select(Actor).where(Actor.telegram_user_id == user_id, Actor.enabled)
    actor = await session.scalar(query.with_for_update(read=True) if lock else query)
    if actor is None:
        return None
    principal = await principal_for_actor(session, actor)
    return principal if permits(principal, Action.PROCESS_INBOX) else None


async def _actor_management_update(
    session: AsyncSession, update: TelegramUpdate, user_id: int, text: JsonValue
) -> bool:
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        data = callback.get("data")
        return isinstance(data, str) and data.startswith("mu")
    if not isinstance(text, str) or text.lstrip().startswith("/"):
        return False
    active = await session.scalar(
        select(EditorialBotInput.id)
        .join(Actor, Actor.id == EditorialBotInput.actor_id)
        .where(
            Actor.telegram_user_id == user_id,
            EditorialBotInput.action.startswith("mu_"),
        )
    )
    return active is not None


def _reply(chat_id: int, text: str) -> TelegramAnswer:
    return {"method": "sendMessage", "chat_id": chat_id, "text": text}


async def _prepare_forward_in_background(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, JobHandler],
    *,
    post_id: UUID,
    user_id: int,
    secret: bytes,
    bot_token: SecretStr | None,
) -> None:
    # The scheduled worker can resume these jobs if the service stops after receipt.
    result = await run_batch(sessions, handlers, max_jobs=2, max_seconds=45)
    if bot_token is None or not result.succeeded:
        return
    async with sessions() as session:
        principal = await _linked_operator(session, user_id)
        if principal is None:
            return
        post = await session.get(ForwardedPost, post_id)
        if post is None:
            return
        draft = await find_forwarded_draft(session, principal, post)
        if draft is None or draft.deleted_at is not None:
            return
        open_draft = dialog_button(
            secret, principal.actor_id, "Открыть комментарий", "draft", draft.id
        )
    answer = dialog_reply(
        user_id,
        "Комментарий подготовлен. Откройте его, чтобы посмотреть проверку фактов.",
        [[open_draft]],
    )
    try:
        await send_private_notice(bot_token, user_id, answer)
    except EditorialBotTransportError:
        return


async def _handle_private_update(
    session: AsyncSession,
    update_id: int,
    update: TelegramUpdate,
    *,
    now: datetime,
    secret: bytes,
    command_handler: CommandHandler | None,
) -> TelegramAnswer | _ForwardReceipt | None:
    contact = _private_contact(update)
    if contact is None:
        return None
    message = contact.message or {}
    forwarded = message.get("forward_origin")
    text = message.get("text")
    token = invitation_token(text) if forwarded is None else None
    if token is not None:
        sender = message.get("from")
        status = await accept_invitation(
            session,
            contact.user_id,
            token,
            now=now,
            sender_username=sender.get("username") if isinstance(sender, dict) else None,
        )
        linked = await _linked_operator(session, contact.user_id)
        if linked is None:
            return _reply(contact.user_id, status)
        session.info["telegram_menu"] = tuple(visible_sections(linked))
        menu = home(linked, partial(dialog_button, secret, linked.actor_id))
        menu["text"] = (
            f"{status}\nЛогин веб-панели: {linked.login}.\n\n"
            "Выберите раздел или перешлите материал в этот чат."
        )
        return menu
    # Account mutations acquire their own lock before they validate the actor and target.
    account_update = forwarded is None and await _actor_management_update(
        session, update, contact.user_id, text
    )
    principal = await _linked_operator(session, contact.user_id, lock=not account_update)
    session.info["telegram_menu"] = tuple(visible_sections(principal)) if principal else ()
    if principal is None:
        callback = update.get("callback_query")
        if isinstance(callback, dict) and callback.get("data") == ACCESS_REQUEST_CALLBACK:
            sender = callback.get("from")
            if isinstance(sender, dict):
                await request_telegram_access(session, contact.user_id, sender, now=now)
                return _reply(
                    contact.user_id,
                    "Запрос доступа отправлен. Бот сообщит, когда администратор добавит вас.",
                )
        command = text.strip().partition(" ")[0].partition("@")[0] if isinstance(text, str) else ""
        opens_menu = command in ("/start", "/help", "/menu") or (
            command.startswith("/") and command[1:] in COMMANDS
        )
        if forwarded is None and opens_menu:
            return dialog_reply(
                contact.user_id,
                "Нажмите «Запросить доступ». Если администратор уже прислал приглашение, "
                "откройте ссылку из приглашения.",
                [[{"text": "Запросить доступ", "callback_data": ACCESS_REQUEST_CALLBACK}]],
            )
        return None
    if forwarded is not None:
        try:
            authorize(principal, Action.PROCESS_INBOX)
        except AuthorizationError:
            return _reply(contact.user_id, "Для пересылок нужен доступ к входящим материалам.")
        post = await accept_forwarded_post(session, principal, update_id, forwarded, now=now)
        if post is None:
            return _reply(contact.user_id, "Не удалось определить источник пересылки.")
        draft = await find_forwarded_draft(session, principal, post)
        if draft is not None and draft.deleted_at is not None:
            return _reply(contact.user_id, "Черновик по этой пересылке уже удалён.")
        if draft is None:
            await enqueue_forward_preparation(session, post, now=now)
        preparation = await read_forward_preparation(session, post) if draft is None else None
        card = forwarded_card(
            contact.user_id,
            post,
            now,
            draft.id if draft else None,
            partial(dialog_button, secret, principal.actor_id),
            preparation=preparation,
        )
        return _ForwardReceipt(post.id, card) if preparation == "queued" else card
    return None if command_handler is None else await command_handler(session, principal, update)


def build_editorial_bot_router(
    sessions: async_sessionmaker[AsyncSession],
    settings: EditorialBotSettings,
    *,
    max_body_bytes: int = 1_048_576,
    command_handler: CommandHandler | None = None,
    job_handlers: Mapping[str, JobHandler] | None = None,
    automatic_adapter_keys: Set[str] = frozenset(),
    image_storage: ImageStorage | None = None,
    bot_token: SecretStr | None = None,
    clock: Clock = utc_now,
) -> APIRouter:
    router = APIRouter()
    menus = PrivateMenus()
    router.include_router(
        build_linking_router(sessions, settings, clock=clock, bot_token=bot_token)
    )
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
        request: Request, response: Response, background_tasks: BackgroundTasks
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
        post_id: UUID | None = None
        menu_names: tuple[str, ...] | None = None
        control_now: tuple[UUID, UUID] | None = None
        urgent_approval: UUID | None = None

        async def apply(session: AsyncSession, _name: str, _body: bytes, now: datetime) -> None:
            nonlocal answer, reply, post_id, urgent_approval, control_now, menu_names
            result = await _handle_private_update(
                session, update_id, update, now=now, secret=secret, command_handler=command_handler
            )
            if isinstance(result, _ForwardReceipt):
                answer, post_id = result.answer, result.post_id
            else:
                answer = result
            menu_names = session.info.get("telegram_menu")
            urgent_approval = session.info.get(URGENT_APPROVAL)
            control_now = session.info.get(CONTROL_NOW)
            if answer is not None:
                reply = JSONResponse(answer)

        accepted = await _store_event(
            sessions, "telegram-editorial", str(update_id), "update", body, clock(), apply
        )
        callback = update.get("callback_query")
        contact = _private_contact(update)
        if accepted and contact and bot_token and menu_names is not None:
            background_tasks.add_task(menus.refresh, bot_token, contact.user_id, menu_names)
        control_handler = (job_handlers or {}).get(CONTROL_DELIVERY_KIND)
        if accepted and control_now is not None and control_handler is not None:
            background_tasks.add_task(dispatch_control_now, sessions, *control_now, control_handler)
        urgent_handler = (job_handlers or {}).get(AUTOMATIC_DELIVERY_KIND)
        if accepted and urgent_approval is not None and urgent_handler is not None:
            background_tasks.add_task(
                dispatch_publication_now,
                sessions,
                urgent_approval,
                handler=urgent_handler,
                adapter_keys=automatic_adapter_keys,
            )
        if (
            accepted
            and post_id is not None
            and contact is not None
            and job_handlers is not None
            and FORWARD_PREPARATION_KIND in job_handlers
        ):
            editorial_jobs = {
                kind: job_handlers[kind]
                for kind in (FORWARD_PREPARATION_KIND, FACT_CHECK_KIND)
                if kind in job_handlers
            }
            background_tasks.add_task(
                _prepare_forward_in_background,
                sessions,
                editorial_jobs,
                post_id=post_id,
                user_id=contact.user_id,
                secret=secret,
                bot_token=bot_token,
            )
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
