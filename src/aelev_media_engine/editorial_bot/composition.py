from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.images import attach_image
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.language_tags import LEGACY_LANGUAGES
from aelev_media_engine.editorial.material_probe import detect_material_language
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.service import (
    MAX_DRAFT_TEXT,
    MAX_DRAFT_TITLE,
    DraftConflict,
    DraftOrigin,
    _checked_text,
    create_draft,
    current_revisions,
    edit_draft,
    get_draft_for_edit,
)
from aelev_media_engine.editorial_bot.dialog_keys import DialogAction, dialog_button
from aelev_media_engine.editorial_bot.dialog_views import home, language_name, language_page, reply
from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
from aelev_media_engine.editorial_bot.input_state import begin_input, clear_input
from aelev_media_engine.editorial_bot.intake import make_forwarded_draft
from aelev_media_engine.editorial_bot.models import EditorialBotInput
from aelev_media_engine.editorial_bot.photo_transport import read_telegram_photo
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.sources.editorial import (
    get_editorial_source,
    get_editorial_source_for_draft,
)
from aelev_media_engine.sources.schemas import SourceKind

type CompositionKind = Literal["own", "external", "forward", "edit"]
type CompositionStep = Literal["compose_title", "compose_body"]

COMPOSITION_STEPS = {"compose_title", "compose_body"}
COMPOSITION_CALLBACKS = {"ctbody", "ctsave", "ctlang", "ctlangpage"}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    kind: CompositionKind
    request_id: UUID
    after: int
    subject: UUID | None = None
    version: int | None = None
    language: Language | None = None
    languages: tuple[Language, ...] = LEGACY_LANGUAGES
    language_page: int = 0
    title: str | None = None
    body: str = ""
    kept_body: bool = False
    photo_id: str | None = None
    awaiting_photo: bool = False

    def selected_language(self) -> Language:
        if self.language is not None:
            return self.language
        detected = detect_material_language(self.body)
        return next(
            (item for item in self.languages if detected and item.base == detected.base),
            self.languages[0],
        )


def _subject(value: UUID | None) -> UUID:
    if value is None:
        raise DraftConflict("Выберите материал ещё раз.")
    return value


class Composition:
    def __init__(
        self,
        session: AsyncSession,
        principal: Principal,
        *,
        secret: bytes,
        update_id: int,
        now: datetime,
        image_storage: ImageStorage | None,
        bot_token: SecretStr | None,
    ) -> None:
        chat_id = principal.telegram_user_id
        if chat_id is None:
            raise AuthorizationError("Свяжите аккаунт редактора с Telegram.")
        self.session = session
        self.principal = principal
        self.secret = secret
        self.update_id = update_id
        self.now = now
        self.image_storage = image_storage
        self.bot_token = bot_token
        self.chat_id = chat_id

    async def start(
        self,
        kind: CompositionKind,
        target: UUID | None = None,
        language: Language | None = None,
        version: int | None = None,
    ) -> TelegramAnswer:
        if kind == "own":
            authorize(self.principal, Action.CREATE_CONTENT)
        request_id = uuid5(
            NAMESPACE_URL, f"aelev:telegram-composition:{self.chat_id}:{self.update_id}"
        )
        data = _Input(
            kind=kind,
            request_id=request_id,
            after=self.update_id,
            subject=target,
            language=language,
            languages=(await read_language_settings(self.session)).languages,
        )
        if kind == "edit":
            draft_id = _subject(target)
            draft = await get_draft_for_edit(self.session, self.principal, draft_id)
            if version is not None and version != draft.version:
                raise DraftConflict("Черновик изменился. Откройте его ещё раз.")
            selected = language or draft.language
            revisions = await current_revisions(self.session, draft.id)
            revision = next((item for item in revisions if item.language == selected), None)
            data = data.model_copy(
                update={
                    "version": draft.version,
                    "language": selected,
                    "title": revision.title if revision is not None else None,
                    "body": revision.text if revision is not None else "",
                    "kept_body": revision is not None,
                }
            )
        elif kind == "forward":
            return await self._keep("compose_body", data)
        elif kind == "external":
            await get_editorial_source_for_draft(self.session, _subject(target))
        return await self._keep("compose_title", data)

    async def receive(
        self, current: EditorialBotInput, text: str | None, photo_id: str | None
    ) -> TelegramAnswer:
        if current.actor_id != self.principal.actor_id or current.action not in COMPOSITION_STEPS:
            return self._stale()
        data = _Input.model_validate(current.data)
        if self.update_id <= data.after:
            return self._stale()
        submitted = (text or "").strip()
        if current.action == "compose_title":
            if not submitted or photo_id is not None:
                return self._render("compose_title", current.id, data)
            title = _checked_text(
                submitted, MAX_DRAFT_TITLE, "Введите заголовок длиной до 300 символов."
            )
            return await self._keep("compose_title", data.model_copy(update={"title": title}))

        if photo_id is not None:
            if data.kind != "own":
                return reply(self.chat_id, "Здесь бот ждёт текст.", [])
            self._require_photo_storage()
            _checked_text(photo_id, 1024, "Не удалось прочитать фото из Telegram.")
            if data.awaiting_photo:
                submitted = ""
            data = data.model_copy(update={"photo_id": photo_id, "awaiting_photo": False})
        elif data.awaiting_photo or not submitted:
            return self._render("compose_body", current.id, data)

        if submitted:
            parts = (data.body, submitted) if data.body and not data.kept_body else (submitted,)
            body = _checked_text(
                "\n\n".join(parts), MAX_DRAFT_TEXT, "Текст должен содержать до 100 000 символов."
            )
            data = data.model_copy(update={"body": body, "kept_body": False})
        return await self._keep("compose_body", data)

    async def callback(
        self, current: EditorialBotInput, action: DialogAction, supplied: str
    ) -> TelegramAnswer | Draft:
        if (
            action.target != current.id
            or current.actor_id != self.principal.actor_id
            or not action.verifies(supplied, self.secret, self.principal.actor_id, str(current.id))
        ):
            return self._stale()
        data = _Input.model_validate(current.data)
        if self.update_id <= data.after:
            return self._stale()
        if action.operation == "ctbody":
            return await self._body_step(current, data, action.position)
        if current.action != "compose_body":
            return self._stale()
        if action.operation == "ctlangpage" and data.kind != "edit":
            return await self._keep(
                "compose_body", data.model_copy(update={"language_page": action.position})
            )
        if action.operation == "ctlang":
            if data.kind == "edit" or not 0 <= action.position < len(data.languages):
                return self._stale()
            language = data.languages[action.position]
            return await self._keep("compose_body", data.model_copy(update={"language": language}))
        if action.operation == "ctsave" and action.position == 0:
            return await self._save(data)
        return self._stale()

    async def _body_step(
        self, current: EditorialBotInput, data: _Input, position: int
    ) -> TelegramAnswer:
        if position == 5:
            await clear_input(self.session, self.principal.actor_id)
            return home(self.principal, self._navigation_button)
        if position == 0 and current.action == "compose_title":
            return await self._keep("compose_body", data)
        if current.action != "compose_body":
            return self._stale()
        if position == 1:
            return await self._keep(
                "compose_title", data.model_copy(update={"awaiting_photo": False})
            )
        if position == 2:
            return await self._keep(
                "compose_body", data.model_copy(update={"body": "", "kept_body": False})
            )
        if position == 3 and data.kind == "own" and data.body:
            self._require_photo_storage()
            return await self._keep(
                "compose_body", data.model_copy(update={"awaiting_photo": True})
            )
        if position == 4 and data.awaiting_photo:
            return await self._keep(
                "compose_body", data.model_copy(update={"awaiting_photo": False, "photo_id": None})
            )
        return self._stale()

    async def _keep(self, step: CompositionStep, data: _Input) -> TelegramAnswer:
        data = data.model_copy(update={"after": self.update_id})
        state = await begin_input(
            self.session, self.principal.actor_id, step, data.model_dump(mode="json"), now=self.now
        )
        return self._render(step, state, data)

    def _button(
        self, label: str, operation: str, flow: UUID, position: int = 0
    ) -> dict[str, JsonValue]:
        return dialog_button(
            self.secret,
            self.principal.actor_id,
            label,
            operation,
            flow,
            position,
            version=str(flow),
        )

    def _navigation_button(
        self, label: str, operation: str, target: UUID | None, position: int
    ) -> dict[str, JsonValue]:
        return dialog_button(
            self.secret, self.principal.actor_id, label, operation, target, position
        )

    def _stale(self) -> TelegramAnswer:
        return reply(
            self.chat_id, "Шаг ввода уже изменился. Используйте кнопки последнего сообщения.", []
        )

    def _render(self, step: CompositionStep, flow: UUID, data: _Input) -> TelegramAnswer:
        cancel = self._button("Отмена", "ctbody", flow, 5)
        if step == "compose_title":
            text = "Напишите заголовок."
            if data.title:
                text += f"\n\n{data.title}"
            next_label = "Далее" if data.title else "Без заголовка"
            return reply(self.chat_id, text, [[self._button(next_label, "ctbody", flow)], [cancel]])
        if data.awaiting_photo:
            return reply(
                self.chat_id,
                "Пришлите фото PNG или JPEG.",
                [[self._button("Без фото", "ctbody", flow, 4)], [cancel]],
            )

        label = "текст поста" if data.kind in ("own", "edit") else "комментарий"
        text = f"Отправьте {label}."
        if data.kind == "forward" and not data.body:
            text = "Напишите, чем материал интересен читателям."
        rows = []
        if data.body:
            excerpt = data.body[:900] + ("…" if len(data.body) > 900 else "")
            text = f"{data.title}\n\n{excerpt}" if data.title else excerpt
            if data.kept_body:
                text += "\n\nОтправьте новый текст, чтобы заменить текущий."
            else:
                text += "\n\nОтправьте ещё одно сообщение, чтобы добавить текст."
            language = data.selected_language()
            text += f"\nЯзык текста — {language_name(language)}."
            save = "Сохранить и проверить" if data.kind == "forward" else "Сохранить черновик"
            rows.append([self._button(save, "ctsave", flow)])
            if data.kind != "edit":
                options = [
                    [self._button(language_name(tag), "ctlang", flow, number)]
                    for number, tag in enumerate(data.languages)
                ]
                rows.extend(
                    language_page(
                        options,
                        data.language_page,
                        lambda label, page: self._button(label, "ctlangpage", flow, page),
                    )
                )
            if data.kind == "own" and self.image_storage is not None and self.bot_token is not None:
                if data.photo_id is not None:
                    text += "\nФото выбрано."
                photo_label = "Заменить фото" if data.photo_id else "Добавить фото"
                rows.append([self._button(photo_label, "ctbody", flow, 3)])
            rows.append([self._button("Заменить текст", "ctbody", flow, 2)])
        if data.kind == "forward":
            if data.body:
                title = "Изменить заголовок" if data.title else "Добавить заголовок"
                rows.append([self._button(title, "ctbody", flow, 1)])
            rows.append([cancel])
        else:
            rows.append([self._button("Назад", "ctbody", flow, 1), cancel])
        return reply(self.chat_id, text, rows)

    def _require_photo_storage(self) -> None:
        if self.image_storage is None or self.bot_token is None:
            raise DraftConflict("Хранилище фото бота пока недоступно.")

    async def _save(self, data: _Input) -> Draft:
        language = data.selected_language()
        if not data.body or data.awaiting_photo:
            raise DraftConflict("Введите текст, подтвердите язык и завершите выбор фото.")
        if data.kind == "edit":
            if data.version is None:
                raise DraftConflict("Откройте черновик ещё раз.")
            draft = await edit_draft(
                self.session,
                self.principal,
                _subject(data.subject),
                expected_version=data.version,
                language=language,
                title=data.title,
                text=data.body,
                replace_title=True,
            )
        elif data.kind == "forward":
            draft = await make_forwarded_draft(
                self.session,
                self.principal,
                _subject(data.subject),
                language=language,
                title=data.title,
                text=data.body,
                image_storage=self.image_storage,
                require_new=True,
            )
        else:
            origin = DraftOrigin(kind=MaterialKind.OWN)
            if data.kind == "external":
                source = await get_editorial_source(self.session, _subject(data.subject))
                if source.kind is not SourceKind.EXTERNAL:
                    raise DraftConflict("Откройте карточку внешнего материала ещё раз.")
                origin = DraftOrigin(
                    kind=MaterialKind.EXTERNAL,
                    source_revision_id=source.id,
                    source_url=source.url,
                    source_name=source.source_name,
                    published_at=source.published_at,
                    attribution="link",
                )
            draft = await create_draft(
                self.session,
                self.principal,
                language=language,
                title=data.title,
                text=data.body,
                request_id=data.request_id,
                origin=origin,
                author_approved=data.kind == "own",
                image_storage=self.image_storage,
            )
            if data.kind == "own" and data.photo_id is not None:
                token, storage = self.bot_token, self.image_storage
                if token is None or storage is None:
                    raise DraftConflict("Хранилище фото бота пока недоступно.")
                content, media_type = await read_telegram_photo(token, data.photo_id)
                await attach_image(
                    self.session,
                    storage,
                    draft,
                    version=draft.version,
                    actor_id=self.principal.actor_id,
                    content=content,
                    media_type=media_type,
                )
        await clear_input(self.session, self.principal.actor_id)
        return draft
