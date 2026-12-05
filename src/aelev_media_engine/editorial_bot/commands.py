import base64
import hmac
from collections.abc import Mapping, Set
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from pydantic import AwareDatetime, JsonValue, SecretStr, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.api import MaterialInput
from aelev_media_engine.editorial.fact_check import request_development_fact_check
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import (
    attach_image,
    get_draft_image,
    read_image,
    require_own_post,
)
from aelev_media_engine.editorial.models import Language, MaterialKind
from aelev_media_engine.editorial.queues import read_development_queue, read_external_queue
from aelev_media_engine.editorial.review import LanguageReviewState, decide_review, get_review
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    DraftOrigin,
    configure_material,
    create_draft,
    edit_draft,
    get_draft,
    get_draft_for_edit,
    list_drafts,
)
from aelev_media_engine.editorial.tags import TagSelection, set_draft_tags
from aelev_media_engine.editorial_bot.ingress import CommandHandler, TelegramAnswer, TelegramUpdate
from aelev_media_engine.editorial_bot.intake import list_forwarded_posts, make_forwarded_draft
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    read_telegram_photo,
    send_private_preview,
)
from aelev_media_engine.publication.approval import approve, get_preview, set_selection
from aelev_media_engine.publication.automatic_operator import list_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schedule import ScheduleNotFound, set_schedule
from aelev_media_engine.publication.schemas import ScheduleInput, SelectionInput
from aelev_media_engine.security.access import AuthorizationError, Principal
from aelev_media_engine.sources.editorial import decide_external_candidate, get_editorial_source
from aelev_media_engine.sources.schemas import SourceKind
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

_HELP = (
    "Редакция AELEV\n\n"
    "/drafts [поиск] — черновики\n"
    "/queues — новости разработки и внешние материалы\n"
    "/incoming — пересылки и рекомендации\n"
    "/candidate ID accepted — принять рекомендацию, rejected — отклонить\n"
    "/new ru Заголовок — собственный пост, текст со следующей строки\n"
    "/photo ID Версия — подпись к фото для собственного поста\n"
    "/forward ID ru Заголовок — комментарий к пересылке со следующей строки\n"
    "/source ID ru Заголовок — комментарий к рекомендации со следующей строки\n"
    "/review ID — тексты и проверка фактов\n"
    "/edit ID Версия ru Заголовок — правка текста со следующей строки\n"
    "/material ID ru — язык статьи или исходного поста\n"
    "/tags ID Версия #Research #Validation — выбрать теги из реестра\n"
    "/proof ID — запустить фактчекинг новости разработки\n"
    "/publish ID [время с часовым поясом] — площадки и согласование выпуска\n"
    "/targets ID Версия Название | Название — изменить выбор площадок\n"
    "/schedule ID 2026-12-05T19:00:00+01:00 — время собственного поста\n"
    "/status ID — результаты отправки"
)
_ACTION_LABELS = {
    "y": "Согласовать тексты",
    "o": "Согласовать с обоснованием",
    "n": "Отклонить тексты",
    "p": "Согласовать выпуск",
}
_REASON_PROMPT = "Укажите причину решения в ответ на это сообщение."
_SCHEDULED_TIME = TypeAdapter(AwareDatetime)


def _reply(
    chat_id: int, text: str, buttons: list[dict[str, JsonValue]] | None = None
) -> TelegramAnswer:
    answer: TelegramAnswer = {"method": "sendMessage", "chat_id": chat_id, "text": text}
    if buttons:
        answer["reply_markup"] = {"inline_keyboard": [[button] for button in buttons]}
    return answer


def _draft_arg(value: str) -> tuple[UUID, str]:
    draft, _, extra = value.partition(" ")
    return UUID(draft), extra.strip()


def _post_arg(value: str) -> tuple[Language, str | None, str]:
    header, _, text = value.partition("\n")
    language, _, title = header.partition(" ")
    return Language(language), title.strip() or None, text.strip()


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _callback(
    secret: bytes, actor_id: UUID, operation: str, draft_id: UUID, page: int, version: str
) -> str:
    reference = f"{operation}.{_encode(draft_id.bytes)}.{page}"
    proof = hmac.digest(secret, f"{actor_id}:{reference}:{version}".encode(), "sha256")
    return f"{reference}.{_encode(proof[:12])}"


def _pieces(text: str, size: int = 3100) -> list[str]:
    return [text[start : start + size] for start in range(0, len(text), size)] or [""]


def _button(text: str, callback: str) -> dict[str, JsonValue]:
    return {"text": text, "callback_data": callback}


def _page_reply(
    chat_id: int,
    *,
    heading: str,
    pages: list[str],
    page: int,
    navigate: str,
    actions: tuple[str, ...],
    secret: bytes,
    actor_id: UUID,
    draft_id: UUID,
    version: str,
) -> TelegramAnswer:
    if not 0 <= page < len(pages):
        return _reply(chat_id, "Эта страница недоступна. Откройте предпросмотр ещё раз.")
    buttons = []
    if page > 0:
        buttons.append(
            _button("Назад", _callback(secret, actor_id, navigate, draft_id, page - 1, version))
        )
    if page + 1 < len(pages):
        buttons.append(
            _button("Далее", _callback(secret, actor_id, navigate, draft_id, page + 1, version))
        )
    else:
        buttons.extend(
            _button(
                _ACTION_LABELS[action.partition("-")[0]],
                _callback(secret, actor_id, action, draft_id, page, version),
            )
            for action in actions
        )
    return _reply(chat_id, f"{heading}\nСтраница {page + 1}/{len(pages)}\n\n{pages[page]}", buttons)


def build_command_handler(
    webhook_secret: SecretStr | None,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter],
    image_storage: ImageStorage | None = None,
    bot_token: SecretStr | None = None,
) -> CommandHandler | None:
    if webhook_secret is None:
        return None
    secret = webhook_secret.get_secret_value().encode()

    async def show_review(
        session: AsyncSession,
        principal: Principal,
        draft_id: UUID,
        page: int = 0,
        supplied: str | None = None,
    ) -> TelegramAnswer:
        chat_id = _chat_id(principal)
        snapshot = await get_review(session, principal, draft_id)
        if supplied is not None and not hmac.compare_digest(
            supplied,
            _callback(secret, principal.actor_id, "r", draft_id, page, snapshot.review_token),
        ):
            return _reply(chat_id, "Тексты изменились. Откройте проверку ещё раз.")
        sections = []
        for language, item in snapshot.languages.items():
            revision = item.revision
            section = f"{language.value} · {item.state.value}\n"
            if revision is not None:
                section += f"{revision.title or ''}\n{revision.text}"
            if item.report is not None:
                for finding in item.report.findings:
                    sources = ", ".join(finding["evidence_urls"])
                    section += f"\n{finding['assertion']} · {finding['verdict']} {sources}"
            sections.append(section)
        states = {item.state for item in snapshot.languages.values()}
        return _page_reply(
            chat_id,
            heading=f"Тексты и факты · {draft_id} · Версия {snapshot.draft.version}",
            pages=_pieces("\n\n".join(sections)),
            page=page,
            navigate="r",
            actions=("o" if LanguageReviewState.WARNING in states else "y", "n"),
            secret=secret,
            actor_id=principal.actor_id,
            draft_id=draft_id,
            version=snapshot.review_token,
        )

    async def show_publication(
        session: AsyncSession,
        principal: Principal,
        draft_id: UUID,
        page: int = 0,
        supplied: str | None = None,
        timestamp: int | None = None,
    ) -> TelegramAnswer:
        chat_id = _chat_id(principal)
        navigation = f"v-{timestamp}" if timestamp is not None else "v"
        action = f"p-{timestamp}" if timestamp is not None else "p"
        preview = await get_preview(
            session,
            principal,
            draft_id,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
        )
        if supplied is not None and not hmac.compare_digest(
            supplied,
            _callback(
                secret, principal.actor_id, navigation, draft_id, page, preview.preview_token
            ),
        ):
            return _reply(chat_id, "Материал или площадки изменились. Откройте выпуск ещё раз.")
        sections = [
            "Площадки: " + (", ".join(preview.available_platform_names) or "пока нет"),
            "Выбор: " + (", ".join(preview.selected_platform_names) or "пост ждёт выбора"),
            f"/targets {draft_id} {preview.selection_version} Название | Название",
            "Назначения: "
            + (", ".join(f"{t.language.value} · {t.url}" for t in preview.targets) or "пока нет"),
        ]
        if preview.source is not None:
            sections.append(f"Источник: {preview.source.url}")
        if preview.tags:
            sections.append(" ".join(preview.tags))
        image_visible = True
        if preview.image is not None:
            image_visible = image_storage is not None and bot_token is not None
            if supplied is None and image_storage is not None and bot_token is not None:
                image = await get_draft_image(session, draft_id)
                if image is None or image.id != preview.image.id:
                    return _reply(chat_id, "Изображение изменилось. Откройте выпуск ещё раз.")
                content = await read_image(image_storage, image)
                await send_private_preview(bot_token, chat_id, content, image.media_type)
            sections.append(
                "Откройте изображение в чате." if image_visible else "Фото пока недоступно в боте."
            )
        if timestamp is not None:
            scheduled_at = datetime.fromtimestamp(timestamp, UTC)
            sections.append(f"Время выпуска: {scheduled_at.isoformat()}")
        if preview.blocker:
            sections.append(f"Состояние: {preview.blocker}")
        sections.extend(
            f"{language.value}\n{text.title or ''}\n{text.text or ''}"
            for language, text in preview.languages.items()
        )
        admissible = preview.blocker in (
            None,
            "choose_destinations",
            "automatic_route_unavailable",
            "unavailable_platforms",
        )
        return _page_reply(
            chat_id,
            heading=f"Выпуск · {draft_id}",
            pages=_pieces("\n\n".join(sections)),
            page=page,
            navigate=navigation,
            actions=(action,) if admissible and image_visible else (),
            secret=secret,
            actor_id=principal.actor_id,
            draft_id=draft_id,
            version=preview.preview_token,
        )

    async def on_callback(
        session: AsyncSession, principal: Principal, supplied: str, *, reason: str | None = None
    ) -> TelegramAnswer:
        if not supplied.isascii() or len(supplied) > 64:
            return _reply(_chat_id(principal), "Откройте материал ещё раз.")
        reference, raw_id, position, _proof = supplied.split(".")
        operation, _, scheduled = reference.partition("-")
        draft_id = UUID(bytes=base64.b64decode(raw_id + "==", altchars=b"-_", validate=True))
        page = int(position)
        chat_id = _chat_id(principal)
        if operation == "r":
            return await show_review(session, principal, draft_id, page, supplied)
        if operation == "v":
            return await show_publication(
                session, principal, draft_id, page, supplied, int(scheduled) if scheduled else None
            )
        if operation in {"y", "n", "o"}:
            snapshot = await get_review(session, principal, draft_id)
            expected = _callback(
                secret, principal.actor_id, operation, draft_id, page, snapshot.review_token
            )
            if hmac.compare_digest(expected, supplied):
                if operation in {"n", "o"} and not reason:
                    answer = _reply(chat_id, f"{_REASON_PROMPT}\n{supplied}")
                    answer["reply_markup"] = {"force_reply": True}
                    return answer
                await decide_review(
                    session,
                    principal,
                    draft_id,
                    expected_version=snapshot.draft.version,
                    expected_review_token=snapshot.review_token,
                    decision=ReviewDecision.REJECTED
                    if operation == "n"
                    else ReviewDecision.ACCEPTED,
                    reason=reason,
                )
                return _reply(
                    chat_id, f"Решение сохранено.\n/review {draft_id}\n/publish {draft_id}"
                )
        elif operation == "p":
            preview = await get_preview(
                session,
                principal,
                draft_id,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            expected = _callback(
                secret, principal.actor_id, reference, draft_id, page, preview.preview_token
            )
            if hmac.compare_digest(expected, supplied):
                await approve(
                    session,
                    principal,
                    draft_id,
                    expected_preview_token=preview.preview_token,
                    scheduled_at=datetime.fromtimestamp(int(scheduled), UTC) if scheduled else None,
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
                return _reply(chat_id, f"Пост в очереди.\n/status {draft_id}\n/schedule {draft_id}")
        return _reply(chat_id, "Предпросмотр изменился или устарел. Откройте материал ещё раз.")

    async def on_message(
        session: AsyncSession,
        principal: Principal,
        text: str,
        update_id: int,
        *,
        photo_id: str | None = None,
    ) -> TelegramAnswer:
        chat_id = _chat_id(principal)
        command, _, argument = text.strip().partition(" ")
        command = command.partition("@")[0]
        argument = argument.strip()
        if command == "/drafts":
            results = await list_drafts(session, principal, limit=10 if not argument else 100)
            lines = [
                f"{title or 'Без заголовка'}\n/review {draft.id}\n/publish {draft.id}"
                for draft, title in results
                if not argument or argument.casefold() in (title or "").casefold()
            ][:10]
            return _reply(chat_id, "\n\n".join(lines)[:3900] or "Черновиков по запросу нет.")
        if command == "/queues":
            development = await read_development_queue(session, principal, limit=4, offset=0)
            external = await read_external_queue(session, principal, limit=4, offset=0)
            sections = []
            for heading, entries in (
                ("Разработка", development.items),
                ("Внешние материалы", external.items),
            ):
                sections.append(heading)
                sections.extend(
                    f"{item.title or item.source_name or item.url or 'Материал'}"
                    f" · {item.state.value}"
                    + (f"\n/review {item.draft_id}" if item.draft_id is not None else "")
                    for item in entries
                )
                if not entries:
                    sections.append("Очередь пуста.")
            return _reply(chat_id, "\n".join(sections)[:3900])
        if command == "/incoming":
            external = await read_external_queue(session, principal, limit=4, offset=0)
            forwards = await list_forwarded_posts(session, principal, limit=4)
            sections = ["Рекомендации"]
            for item in external.candidates:
                sections.append(
                    f"{item.source_name}\n{item.url}\n{item.selection_reason or ''}"
                    f"\n/candidate {item.id} accepted\n/source {item.id}"
                )
            if not external.candidates:
                sections.append("Рекомендаций пока нет.")
            sections.append("Пересылки")
            sections.extend(
                f"{post.source_name or 'Источник скрыт'}\n{post.url or 'Адрес отсутствует'}"
                f"\n/forward {post.id}"
                for post in forwards
            )
            if not forwards:
                sections.append("Пересылок пока нет.")
            return _reply(chat_id, "\n\n".join(sections)[:3900])
        if command == "/candidate":
            candidate_id, decision = _draft_arg(argument)
            if decision not in ("accepted", "rejected"):
                return _reply(chat_id, "Введите accepted или rejected после ID кандидата.")
            await decide_external_candidate(
                session,
                principal,
                candidate_id,
                "accepted" if decision == "accepted" else "rejected",
            )
            return _reply(chat_id, f"Решение сохранено.\n/source {candidate_id}\n/incoming")
        if command in {"/new", "/forward", "/source"}:
            if command == "/forward":
                post_id, argument = _draft_arg(argument)
                language, title, body = _post_arg(argument)
                draft = await make_forwarded_draft(
                    session,
                    principal,
                    post_id,
                    language=language,
                    title=title,
                    text=body,
                    image_storage=image_storage,
                )
            elif command == "/source":
                revision_id, argument = _draft_arg(argument)
                language, title, body = _post_arg(argument)
                item = await get_editorial_source(session, revision_id)
                if item.kind is not SourceKind.EXTERNAL:
                    return _reply(chat_id, "Новости разработки берите в /queues.")
                draft = await create_draft(
                    session,
                    principal,
                    language=language,
                    title=title,
                    text=body,
                    request_id=uuid5(
                        NAMESPACE_URL, f"aelev:telegram-editorial:{chat_id}:{update_id}"
                    ),
                    image_storage=image_storage,
                    origin=DraftOrigin(
                        kind=MaterialKind.EXTERNAL,
                        source_revision_id=item.id,
                        source_url=item.url,
                        source_name=item.source_name,
                        published_at=item.published_at,
                        attribution="link",
                    ),
                )
            else:
                language, title, body = _post_arg(argument)
                draft = await create_draft(
                    session,
                    principal,
                    language=language,
                    title=title,
                    text=body,
                    origin=DraftOrigin(kind=MaterialKind.OWN),
                    request_id=uuid5(
                        NAMESPACE_URL, f"aelev:telegram-editorial:{chat_id}:{update_id}"
                    ),
                )
                if photo_id is not None:
                    if bot_token is None or image_storage is None:
                        raise DraftConflict("Хранилище фото бота пока недоступно.")
                    content, media_type = await read_telegram_photo(bot_token, photo_id)
                    await attach_image(
                        session,
                        image_storage,
                        draft,
                        version=draft.version,
                        actor_id=principal.actor_id,
                        content=content,
                        media_type=media_type,
                    )
            return _reply(chat_id, f"Черновик создан.\n/review {draft.id}")
        if command == "/photo":
            draft_id, raw_version = _draft_arg(argument)
            if photo_id is None or bot_token is None or image_storage is None:
                return _reply(chat_id, "Отправьте PNG или JPEG с этой командой в подписи.")
            draft = await get_draft_for_edit(session, principal, draft_id)
            require_own_post(draft)
            if draft.version != int(raw_version):
                raise DraftConflict("Черновик изменился. Откройте /review ещё раз.")
            content, media_type = await read_telegram_photo(bot_token, photo_id)
            await attach_image(
                session,
                image_storage,
                draft,
                version=draft.version,
                actor_id=principal.actor_id,
                content=content,
                media_type=media_type,
            )
            return _reply(chat_id, f"Фото сохранено.\n/review {draft_id}")
        if command in {
            "/review",
            "/edit",
            "/material",
            "/tags",
            "/proof",
            "/publish",
            "/targets",
            "/schedule",
            "/status",
        }:
            draft_id, extra = _draft_arg(argument)
            if command == "/review":
                return await show_review(session, principal, draft_id)
            if command == "/edit":
                version, _, post = extra.partition(" ")
                language, title, body = _post_arg(post)
                await edit_draft(
                    session,
                    principal,
                    draft_id,
                    expected_version=int(version),
                    language=language,
                    title=title,
                    text=body,
                )
                return await show_review(session, principal, draft_id)
            if command == "/material":
                language_name, _, article_url = extra.partition(" ")
                draft = await get_draft(session, principal, draft_id)
                material = MaterialInput.model_validate(
                    {
                        "material_language": language_name,
                        "article_url": article_url or draft.article_url,
                    }
                ).material()
                await configure_material(
                    session,
                    principal,
                    draft_id,
                    expected_version=draft.version,
                    material=material,
                )
                return await show_review(session, principal, draft_id)
            if command == "/tags":
                version, _, names = extra.partition(" ")
                await set_draft_tags(
                    session,
                    principal,
                    draft_id,
                    TagSelection(version=int(version), tags=names.split()),
                )
                return await show_review(session, principal, draft_id)
            if command == "/proof":
                status = await request_development_fact_check(session, principal, draft_id)
                return _reply(chat_id, f"Проверка: {status}\n/review {draft_id}")
            if command == "/publish":
                timestamp = (
                    int(_SCHEDULED_TIME.validate_python(extra).timestamp()) if extra else None
                )
                return await show_publication(session, principal, draft_id, timestamp=timestamp)
            if command == "/targets":
                version, _, names = extra.partition(" ")
                await set_selection(
                    session,
                    principal,
                    draft_id,
                    SelectionInput(
                        expected_version=int(version),
                        platform_names=frozenset(
                            name.strip() for name in names.split("|") if name.strip()
                        ),
                    ),
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
                return await show_publication(session, principal, draft_id)
            if command == "/schedule":
                preview = await get_preview(
                    session,
                    principal,
                    draft_id,
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
                if preview.approval is None or not preview.approval.current:
                    return _reply(chat_id, f"Сначала согласуйте выпуск.\n/publish {draft_id}")
                await set_schedule(
                    session,
                    principal,
                    draft_id,
                    ScheduleInput(
                        approval_id=preview.approval.id, scheduled_at=datetime.fromisoformat(extra)
                    ),
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
                return _reply(chat_id, f"Время сохранено.\n/status {draft_id}")
            deliveries = await list_automatic_deliveries(session, principal, draft_id)
            return _reply(
                chat_id,
                "\n".join(
                    f"{entry.destination_url} · {entry.attempt_state or entry.job_state}"
                    for entry in deliveries
                )[:3900]
                or "Попыток отправки пока нет.",
            )
        return _reply(chat_id, _HELP)

    async def handle(
        session: AsyncSession, principal: Principal, update: TelegramUpdate
    ) -> TelegramAnswer | None:
        callback = update.get("callback_query")
        message = update.get("message")
        try:
            async with session.begin_nested():
                if isinstance(callback, dict) and isinstance(data := callback.get("data"), str):
                    return await on_callback(session, principal, data)
                if isinstance(message, dict):
                    text = message.get("text") or message.get("caption")
                    if not isinstance(text, str):
                        return None
                    photo_id = _photo_id(message)
                    previous = message.get("reply_to_message")
                    if isinstance(previous, dict) and isinstance(
                        prompt := previous.get("text"), str
                    ):
                        first_line, _, proof = prompt.partition("\n")
                        if first_line == _REASON_PROMPT and proof.startswith(("n.", "o.")):
                            return await on_callback(session, principal, proof, reason=text.strip())
                    update_id = update.get("update_id")
                    if type(update_id) is int:
                        return await on_message(
                            session, principal, text, update_id, photo_id=photo_id
                        )
        except (
            DraftConflict,
            DraftNotFound,
            PublicationConflict,
            ScheduleNotFound,
            AuthorizationError,
            SourceConflict,
            SourceNotFound,
            SourcePermissionDenied,
        ) as error:
            return _reply(_chat_id(principal), str(error))
        except HTTPException as error:
            return _reply(_chat_id(principal), str(error.detail))
        except (EditorialBotTransportError, ImageStorageUnavailable):
            return _reply(_chat_id(principal), "Фото пока недоступно. Повторите команду.")
        except (ValidationError, ValueError, OverflowError, OSError):
            return _reply(_chat_id(principal), "Проверьте команду и её параметры. Откройте /help.")
        return None

    return handle


def _photo_id(message: dict[str, JsonValue]) -> str | None:
    photos = message.get("photo")
    if isinstance(photos, list):
        for item in reversed(photos):
            if isinstance(item, dict) and isinstance(file_id := item.get("file_id"), str):
                return file_id
    document = message.get("document")
    if (
        isinstance(document, dict)
        and document.get("mime_type") in ("image/jpeg", "image/png")
        and isinstance(file_id := document.get("file_id"), str)
    ):
        return file_id
    return None


def _chat_id(principal: Principal) -> int:
    if principal.telegram_user_id is None:
        raise AuthorizationError("Свяжите аккаунт редактора с Telegram.")
    return principal.telegram_user_id
