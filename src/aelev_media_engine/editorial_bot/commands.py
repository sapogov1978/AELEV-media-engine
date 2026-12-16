import json
import re
from collections.abc import Awaitable, Callable, Mapping, Set
from datetime import UTC, datetime
from typing import TypedDict, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import JsonValue, SecretStr, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.telegram.formatting import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    render_telegram_post,
)
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto
from aelev_media_engine.analytics.audience import AudienceOverview
from aelev_media_engine.editorial.api import MaterialInput
from aelev_media_engine.editorial.fact_check import request_manual_fact_check
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import (
    attach_image,
    get_draft_image,
    read_image,
)
from aelev_media_engine.editorial.material_policy import (
    available_release_languages,
    material_audiences,
)
from aelev_media_engine.editorial.models import (
    Draft,
    EditorialTag,
    Language,
    MaterialKind,
    MaterialLanguage,
)
from aelev_media_engine.editorial.review import (
    LanguageReviewState,
    ReviewSnapshot,
    decide_review,
    get_review,
    set_release_languages,
)
from aelev_media_engine.editorial.review_models import ReviewDecision, ReviewStage
from aelev_media_engine.editorial.review_presence import end_review_session, start_review_session
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    can_edit_draft,
    configure_material,
    current_original_titles,
    delete_draft,
    draft_release_states,
    get_draft,
    get_draft_for_edit,
    request_editor_review,
)
from aelev_media_engine.editorial.tags import MAX_DRAFT_TAGS, TagSelection, set_draft_tags
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.editorial_bot import (
    native_accounts,
    native_distribution,
    native_languages,
    native_platforms,
    native_sources,
    native_variants,
    native_workspace,
)
from aelev_media_engine.editorial_bot.composition import Composition
from aelev_media_engine.editorial_bot.dialog_keys import DialogAction, dialog_button
from aelev_media_engine.editorial_bot.dialog_views import (
    LANGUAGE_PAGE_SIZE,
    MATERIAL_LABELS,
    ButtonRows,
    IncomingSection,
    QueueSection,
    drafts,
    forwarded_card,
    home,
    incoming,
    inline_keyboard,
    language_name,
    language_page,
    plan,
    queues,
    reply,
)
from aelev_media_engine.editorial_bot.fact_report import render_report, report_controls
from aelev_media_engine.editorial_bot.forward_preparation import (
    enqueue_forward_preparation,
    read_forward_preparation,
)
from aelev_media_engine.editorial_bot.ingress import (
    URGENT_APPROVAL,
    CommandHandler,
    TelegramAnswer,
    TelegramUpdate,
)
from aelev_media_engine.editorial_bot.input_state import (
    begin_input,
    clear_input,
    current_input,
    lock_editorial_input,
)
from aelev_media_engine.editorial_bot.intake import (
    ForwardedDraftExists,
    find_forwarded_draft,
    get_forwarded_post_for_comment,
)
from aelev_media_engine.editorial_bot.menu import ACTION_SECTIONS, COMMANDS
from aelev_media_engine.editorial_bot.models import EditorialBotInput, ForwardedPost
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    read_telegram_photo,
    send_private_post_preview,
    send_private_preview,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import (
    approve,
    finalize_ranked_review,
    get_preview,
    set_development_channel,
    set_selection,
)
from aelev_media_engine.publication.automatic_operator import list_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.control_transport import REJECTION_MESSAGES
from aelev_media_engine.publication.development_queue import DEFAULT_DEVELOPMENT_TAG
from aelev_media_engine.publication.external_planning import reserve_urgent_external
from aelev_media_engine.publication.external_quota import read_external_quota
from aelev_media_engine.publication.models import PublicationSchedule
from aelev_media_engine.publication.publisher_runtime import ControlValidator
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PlatformNotFound,
    PublicationConflict,
)
from aelev_media_engine.publication.schedule import ScheduleNotFound, read_schedule, set_schedule
from aelev_media_engine.publication.schemas import (
    ApprovalView,
    AutomaticRouteOption,
    PublicationPreview,
    ScheduleInput,
    SelectionInput,
)
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    permits,
)
from aelev_media_engine.sources.editorial import (
    decide_external_candidate,
    get_editorial_source,
    list_editorial_sources,
)
from aelev_media_engine.sources.schemas import SourceKind
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)


def _material_languages(draft: Draft) -> tuple[Language, ...]:
    tags = (Language(tag).base for tag in draft.working_languages)
    return tuple(map(Language, dict.fromkeys((*tags, "en"))))


_STATES = {
    "missing": "текст ещё не готов",
    "stale": "нужно обновить текст",
    "pending": "проверяем факты",
    "optional": "проверка по запросу",
    "passed": "факты проверены",
    "warning": "есть замечания",
    "failed": "факты требуют правки",
}
_BLOCKERS = {
    "material_language_required": "Укажите язык оригинала.",
    "choose_destinations": "Пост будет ждать выбора площадок.",
    "unavailable_platforms": "Пост будет ждать доступных площадок.",
    "duplicate_destinations": "Выберите разные назначения для публикации.",
    "review_pending": "Сначала согласуйте тексты.",
    "image_required": "Добавьте фото перед выпуском.",
    "cover_required": "Загрузите обложку в настройках новостей разработки.",
    "expired": "Срок актуальности материала истёк.",
    "source_unavailable": "Источник сейчас недоступен.",
    "automatic_route_unavailable": "Пост будет ждать подключения площадки.",
}
_WAITING_FOR_ROUTE = {"choose_destinations", "unavailable_platforms", "automatic_route_unavailable"}
_DELIVERY = {
    "reserved": "Готовится к отправке",
    "accepted": "Площадка приняла запрос",
    "unknown": "Проверяем результат отправки",
    "published": "Опубликовано",
    "absent": "Площадка не нашла пост",
    "queued": "В очереди",
    "running": "Отправляем",
    "succeeded": "Проверка завершена",
    "failed": "Ошибка отправки",
}
_IDENTIFIERS = re.compile(r"\b(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{32,64})\b", re.I)
_NATIVE_SECTIONS = {
    "internal_sources": native_sources.open_section,
    "external_sources": native_sources.open_section,
    "tags": native_sources.open_section,
    "languages": native_languages.open_section,
    "platforms": native_platforms.open_section,
    "adapter_requests": native_platforms.open_section,
    "reports": native_accounts.open_section,
    "users": native_accounts.open_section,
    "distribution": native_distribution.open_section,
}
_NATIVE_CALLBACKS = {
    "ms": native_sources.callback,
    "mp": native_platforms.callback,
    "mu": native_accounts.callback,
    "md": native_distribution.callback,
    "ml": native_languages.callback,
    "mv": native_variants.callback,
}
_NATIVE_INPUTS = {
    "ms_": native_sources.receive,
    "mp_": native_platforms.receive,
    "mu_": native_accounts.receive,
    "md_": native_distribution.receive,
    "ml_": native_languages.receive,
    "mv_": native_variants.receive,
}


class _Adapters(TypedDict):
    automatic_adapter_keys: Set[str]
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter]


def _platform_version(preview: PublicationPreview) -> str:
    if preview.development_channels:
        identities = [
            (str(item.destination_id), item.included) for item in preview.development_channels
        ]
        return preview.preview_token + ":" + json.dumps(identities)
    return preview.preview_token + ":" + json.dumps(preview.available_platform_names)


def _route_options(preview: PublicationPreview) -> list[AutomaticRouteOption]:
    return [
        option
        for option in preview.available_automatic_routes
        if option.platform_name in preview.selected_platform_names
    ]


def _route_version(preview: PublicationPreview) -> str:
    identities = ",".join(str(option.route_id) for option in _route_options(preview))
    return f"{preview.preview_token}:{identities}"


def _saved_list(data: JsonValue) -> list[str]:
    if not isinstance(data, list) or not all(isinstance(value, str) for value in data):
        raise ValueError("Список устарел")
    return cast(list[str], data)


def _parts(text: str, limit: int = 3200) -> list[str]:
    pages = []
    while len(text) > limit:
        end = text.rfind("\n", limit // 2, limit)
        if end < 0:
            end = limit
        pages.append(text[:end])
        text = text[end:]
    return [*pages, text]


class _Dialog:
    def __init__(
        self,
        session: AsyncSession,
        principal: Principal,
        update_id: int,
        *,
        secret: bytes,
        automatic_adapter_keys: Set[str],
        automatic_adapters: Mapping[str, AutomaticDeliveryAdapter],
        image_storage: ImageStorage | None,
        bot_token: SecretStr | None,
        control_adapter_keys: Set[str] = frozenset(),
        control_validators: Mapping[str, ControlValidator] | None = None,
        controls_without_lookup: Set[str] = frozenset(),
        refresh_adapters: Callable[[], Awaitable[None]] | None = None,
        incoming_message_id: int | None = None,
        public_origin: str | None = None,
        audience: AudienceOverview | None = None,
        ranked_external: bool = False,
    ) -> None:
        if principal.telegram_user_id is None:
            raise AuthorizationError("Для работы нужен личный чат редактора")
        self.session = session
        self.principal = principal
        self.chat_id = principal.telegram_user_id
        self.update_id = update_id
        self.secret = secret
        self.image_storage = image_storage
        self.bot_token = bot_token
        self.control_adapter_keys = control_adapter_keys
        self.control_validators = control_validators if control_validators is not None else {}
        self.controls_without_lookup = controls_without_lookup
        self.refresh_adapters = refresh_adapters
        self.incoming_message_id = incoming_message_id
        self.public_origin = public_origin
        self.audience = audience if audience is not None else AudienceOverview({})
        self.ranked_external = ranked_external
        self.adapters: _Adapters = {
            "automatic_adapter_keys": automatic_adapter_keys,
            "automatic_adapters": automatic_adapters,
        }
        self.now = utc_now()
        self.composition = Composition(
            session,
            principal,
            secret=secret,
            update_id=update_id,
            now=self.now,
            image_storage=image_storage,
            bot_token=bot_token,
        )

    def button(
        self,
        label: str,
        operation: str,
        target: UUID | None = None,
        position: int = 0,
        *,
        version: str = "navigation",
    ) -> dict[str, JsonValue]:
        return dialog_button(
            self.secret,
            self.principal.actor_id,
            label,
            operation,
            target,
            position,
            version=version,
        )

    def verifies(self, action: DialogAction, supplied: str, version: str = "navigation") -> bool:
        return action.verifies(supplied, self.secret, self.principal.actor_id, version)

    def message(
        self, text: str, *rows: list[dict[str, JsonValue]], draft: UUID | None = None
    ) -> TelegramAnswer:
        navigation = [self.button("В меню", "home")]
        if draft is not None:
            navigation.insert(0, self.button("Открыть черновик", "draft", draft))
        return reply(self.chat_id, text, [*rows, navigation])

    def stale(self, draft: UUID | None = None) -> TelegramAnswer:
        return self.message("Кнопка устарела. Откройте актуальную карточку.", draft=draft)

    def form_rows(self, label: str, section: str) -> ButtonRows:
        if self.public_origin is None or self.bot_token is None:
            return []
        return [
            [{"text": label, "web_app": {"url": f"{self.public_origin}/telegram/forms/{section}"}}]
        ]

    async def open_section(self, name: str, page: int = 0) -> TelegramAnswer:
        section = COMMANDS[name]
        authorize(self.principal, section.permission)
        native_section = _NATIVE_SECTIONS.get(name)
        if native_section is not None:
            answer = await native_section(self, name, page)
            markup = answer.get("reply_markup")
            if isinstance(markup, dict) and isinstance(
                keyboard := markup.get("inline_keyboard"), list
            ):
                for row in self.form_rows(
                    "Открыть форму · " + section.title, name.replace("_", "-")
                ):
                    keyboard.insert(max(0, len(keyboard) - 1), list(row))
            return answer
        if name == "approvals":
            return await drafts(
                self.session, self.principal, page=page, button=self.button, for_release=True
            )
        return await native_workspace.open_section(self, name, page)

    async def begin(self, action: str, **data: JsonValue) -> UUID:
        return await begin_input(
            self.session,
            self.principal.actor_id,
            action,
            {**data, "after": self.update_id},
            now=self.now,
        )

    async def clear(self) -> None:
        await clear_input(self.session, self.principal.actor_id)

    async def preview(self, draft_id: UUID, *, for_display: bool = True) -> PublicationPreview:
        # Команды публикации проверяют токен под собственными блокировками.
        return await get_preview(
            self.session,
            self.principal,
            draft_id,
            lock_source_policy=for_display,
            lock_draft=for_display,
            **self.adapters,
        )

    async def start_review(self, draft_id: UUID) -> TelegramAnswer | None:
        draft = await get_draft(self.session, self.principal, draft_id, lock=False)
        if not await can_edit_draft(self.session, self.principal, draft):
            return None
        result = await start_review_session(
            self.session, self.principal, draft_id, self.principal.actor_id
        )
        if result.acquired:
            return None
        status = (
            "Вы открыли черновик в веб-панели."
            if result.presence.mine
            else f"Черновик в работе у {result.presence.editor}."
        )
        return self.message(
            status,
            [self.button("Проверить снова", "draft", draft_id)],
            [self.button("К черновикам", "drafts")],
        )

    async def draft_card(self, draft_id: UUID, notice: str | None = None) -> TelegramAnswer:
        snapshot = await get_review(self.session, self.principal, draft_id)
        draft = snapshot.draft
        if draft.kind is MaterialKind.EXTERNAL:
            return await self.review_card(draft_id, notice=notice, snapshot=snapshot)
        original = snapshot.languages[draft.language].revision
        title = original.title if original is not None else None
        kind = MATERIAL_LABELS[draft.kind]
        if draft.kind is MaterialKind.OWN and snapshot.stage is ReviewStage.ORIGINAL:
            status = _STATES[snapshot.languages[draft.language].state.value]
            statuses = f"{language_name(draft.language)} · {status}"
        elif len(snapshot.languages) > LANGUAGE_PAGE_SIZE:
            status = _STATES[snapshot.languages[draft.language].state.value]
            statuses = (
                f"{language_name(draft.language)} · {status}\nЯзыков: {len(snapshot.languages)}"
            )
        else:
            statuses = "\n".join(
                f"{language_name(language)} · {_STATES[item.state.value]}"
                for language, item in snapshot.languages.items()
            )
        can_publish = permits(self.principal, Action.APPROVE_PUBLICATION)
        editable = not draft.archived_at and await can_edit_draft(
            self.session, self.principal, draft
        )
        rows = [[self.button("Тексты и факты", "reviews", draft_id)]]
        if editable:
            rows[0].append(self.button("Изменить текст", "edit", draft_id))
            rows.append([self.button("Теги", "tags", draft_id)])
            if draft.kind is MaterialKind.OWN:
                rows[-1].append(self.button("Фото", "photo", draft_id))
        if can_publish:
            rows.append(
                [
                    self.button("Подготовить выпуск", "release", draft_id),
                    self.button("Статус отправки", "status", draft_id),
                ]
            )
            if draft.author_approved or draft.kind is MaterialKind.DEVELOPMENT:
                rows.append([self.button("Проверить факты", "proof", draft_id)])
            if draft.kind is not MaterialKind.OWN or snapshot.stage is ReviewStage.LOCALIZED:
                rows.append([self.button("Языки выпуска", "matlangs", draft_id)])
        if editable and (handoff := await self.handoff_button(draft)) is not None:
            rows.append([handoff])
        rows.extend(report_controls(self, snapshot))
        if remove := await self.delete_button(draft):
            rows.append([remove])
        rows.append([self.button("Завершить обзор", "endreview", draft_id)])
        heading = f"{title or 'Черновик без заголовка'}\n{kind}\n\n{statuses}"
        if draft.editor_requested_at is not None:
            heading += "\nПередано редактору"
        return self.message(f"{notice}\n\n{heading}" if notice else heading, *rows)

    async def delete_button(self, draft: Draft) -> dict[str, JsonValue] | None:
        if not permits(self.principal, Action.CREATE_CONTENT):
            return None
        if (await draft_release_states(self.session, [draft]))[draft.id].deletion_blocker:
            return None
        return self.button("Удалить черновик", "askdelete", draft.id, version=str(draft.version))

    async def handoff_button(self, draft: Draft) -> dict[str, JsonValue] | None:
        if (
            draft.kind is MaterialKind.OWN
            or draft.editor_requested_at is not None
            or await self.session.get(PublicationSchedule, draft.id) is not None
        ):
            return None
        return self.button("Передать редактору", "handoff", draft.id, version=str(draft.version))

    def pages(
        self,
        draft_id: UUID,
        heading: str,
        text: str,
        *,
        page: int,
        operation: str,
        version: str,
        actions: list[dict[str, JsonValue]],
        tools: ButtonRows | None = None,
        page_target: UUID | None = None,
        page_length: int = 3200,
    ) -> TelegramAnswer:
        pages = _parts(text, page_length)
        if not 0 <= page < len(pages):
            return self.stale(draft_id)
        rows = []
        navigation = []
        if page:
            navigation.append(
                self.button("Назад", operation, page_target or draft_id, page - 1, version=version)
            )
        if page + 1 < len(pages):
            navigation.append(
                self.button("Далее", operation, page_target or draft_id, page + 1, version=version)
            )
        if navigation:
            rows.append(navigation)
        if tools:
            rows.extend(tools)
        if page + 1 == len(pages):
            rows.extend([action] for action in actions)
        progress = f" · {page + 1} из {len(pages)}" if len(pages) > 1 else ""
        return self.message(f"{heading}{progress}\n\n{pages[page]}", *rows, draft=draft_id)

    async def review_card(
        self,
        draft_id: UUID,
        *,
        action: DialogAction | None = None,
        supplied: str = "",
        notice: str | None = None,
        snapshot: ReviewSnapshot | None = None,
    ) -> TelegramAnswer:
        if snapshot is None:
            snapshot = await get_review(self.session, self.principal, draft_id, lock=action is None)
        version = snapshot.review_token
        page = action.position if action else 0
        if action and not self.verifies(action, supplied, version):
            return self.stale(draft_id)
        if action and (busy := await self.start_review(draft_id)) is not None:
            return busy
        original = snapshot.stage == ReviewStage.ORIGINAL
        external = snapshot.draft.kind is MaterialKind.EXTERNAL
        stopped = await self.stopped_preparation(snapshot) if external else {}
        decided = (
            snapshot.decision is not None and snapshot.decision.decision is ReviewDecision.ACCEPTED
        )
        sections = []
        if notice:
            sections.append(notice)
        if (
            snapshot.draft.editor_requested_at is not None
            and notice != "Черновик передан редактору."
        ):
            sections.append("Передано редактору")
        if external and snapshot.draft.source_url:
            sections.append(f"Оригинал · {snapshot.draft.source_url}")
        for language, item in snapshot.languages.items():
            if original and language != snapshot.draft.language:
                continue
            status = stopped.get(language, _STATES[item.state.value])
            if (
                external
                and not original
                and language not in stopped
                and item.state in {LanguageReviewState.MISSING, LanguageReviewState.STALE}
            ):
                status = "готовим перевод"
            section = [f"{language_name(language)} · {status}"]
            if item.revision is not None:
                section.extend([item.revision.title or "", item.revision.text])
            sections.append("\n".join(part for part in section if part))
        actions = self.review_buttons(snapshot)
        tools = report_controls(self, snapshot)
        can_publish = permits(self.principal, Action.APPROVE_PUBLICATION)
        if snapshot.draft.kind is MaterialKind.OWN and not original:
            tools.insert(0, [self.button("Обновить", "reviews", draft_id)])
            if can_publish:
                actions.append(self.button("Подготовить выпуск", "release", draft_id))
        heading = "Исходный текст" if original else "Тексты публикации"
        if external:
            if original:
                heading = "Комментарий"
            tools.insert(
                0,
                [self.button("Обновить", "reviews", draft_id)],
            )
            if can_publish:
                tools[0].append(self.button("Предпросмотр в Telegram", "render", draft_id))
                if decided:
                    actions.append(self.button("Подготовить выпуск", "release", draft_id))
                    actions.append(self.button("Статус отправки", "status", draft_id))
            draft = snapshot.draft
            if not draft.archived_at and await can_edit_draft(self.session, self.principal, draft):
                actions.extend(
                    [
                        self.button("Изменить текст", "edit", draft_id),
                        self.button("Теги", "tags", draft_id),
                        self.button("Фото", "photo", draft_id),
                    ]
                )
                if can_publish:
                    actions.append(self.button("Язык и ссылка", "material", draft_id))
                if (handoff := await self.handoff_button(draft)) is not None:
                    actions.append(handoff)
            if remove := await self.delete_button(draft):
                tools.append([remove])
        tools.append([self.button("Завершить обзор", "endreview", draft_id)])
        return self.pages(
            draft_id,
            heading,
            "\n\n".join(sections),
            page=page,
            operation="review",
            version=version,
            actions=actions,
            tools=tools,
        )

    def review_buttons(self, snapshot: ReviewSnapshot) -> list[dict[str, JsonValue]]:
        if not permits(self.principal, Action.APPROVE_PUBLICATION):
            return []
        if snapshot.decision is not None and snapshot.decision.decision is ReviewDecision.ACCEPTED:
            return []
        draft = snapshot.draft
        original = snapshot.stage is ReviewStage.ORIGINAL
        if draft.author_approved and not original:
            return []
        external = draft.kind is MaterialKind.EXTERNAL
        languages = (
            [snapshot.languages[draft.language]] if original else snapshot.languages.values()
        )
        states = {item.state for item in languages}
        if snapshot.source_approved:
            states -= {
                LanguageReviewState.PENDING,
                LanguageReviewState.FAILED,
                LanguageReviewState.WARNING,
            }
        actions = []
        if external and draft.material_language is None:
            actions.append(self.button("Указать язык оригинала", "material", draft.id))
        elif (not external or available_release_languages(draft)) and not states & {
            LanguageReviewState.MISSING,
            LanguageReviewState.STALE,
            LanguageReviewState.PENDING,
            LanguageReviewState.FAILED,
        }:
            warning = LanguageReviewState.WARNING in states and not draft.author_approved
            operation = "warn" if warning else "accept"
            if external:
                label = (
                    "Согласовать к публикации"
                    if snapshot.source_approved
                    else "Согласовать комментарий"
                    if original
                    else "Согласовать тексты"
                )
                actions.extend(
                    self.button(caption, action, draft.id, choice, version=snapshot.review_token)
                    for choice, action, caption in (
                        (1, operation, label),
                        (2, "accept", f"{label} без ссылок фактчекинга"),
                    )
                )
            else:
                label = "Утвердить оригинал" if original else "Утвердить тексты"
                if warning and snapshot.include_fact_citations:
                    label = "Утвердить с обоснованием"
                actions.append(
                    self.button(
                        label,
                        operation if snapshot.include_fact_citations else "accept",
                        draft.id,
                        version=snapshot.review_token,
                    )
                )
        rejected = "Не согласовано" if external else "Вернуть на доработку"
        actions.append(self.button(rejected, "reject", draft.id, version=snapshot.review_token))
        return actions

    async def stopped_preparation(self, snapshot: ReviewSnapshot) -> dict[Language, str]:
        waiting_for_check = {
            str(item.revision.id): language
            for language, item in snapshot.languages.items()
            if item.revision is not None and item.state is LanguageReviewState.PENDING
        }
        waiting_for_translation = {
            language.value: language
            for language, item in snapshot.languages.items()
            if item.state in {LanguageReviewState.MISSING, LanguageReviewState.STALE}
        }
        pending = []
        if waiting_for_check:
            pending.append(
                (Job.kind == FACT_CHECK_KIND) & Job.idempotency_key.in_(waiting_for_check)
            )
        if waiting_for_translation and snapshot.original_decision is not None:
            pending.append(
                (Job.kind == TRANSLATION_KIND)
                & (Job.payload["approval_id"].as_string() == str(snapshot.original_decision.id))
                & Job.payload["target_language"].as_string().in_(waiting_for_translation)
            )
        if not pending:
            return {}
        records = await self.session.scalars(
            select(Job)
            .where(Job.state.in_((JobState.SUCCEEDED, JobState.DEAD_LETTER)), or_(*pending))
            .order_by(Job.created_at)
        )
        messages = {}
        for job in records:
            if job.kind == FACT_CHECK_KIND:
                language = waiting_for_check[job.idempotency_key]
                messages[language] = "фактчекинг завершился без отчёта"
            else:
                language = waiting_for_translation[str(job.payload["target_language"])]
                messages[language] = "перевод завершился без результата"
        return messages

    async def publication_card(
        self,
        draft_id: UUID,
        *,
        action: DialogAction | None = None,
        supplied: str = "",
        scheduled: datetime | None = None,
        state: EditorialBotInput | None = None,
        review_locked: bool = False,
    ) -> TelegramAnswer:
        preview = await self.preview(draft_id, for_display=not review_locked)
        review = await get_review(self.session, self.principal, draft_id)
        version = preview.preview_token
        if state is not None:
            if state.data.get("preview") != version:
                return self.stale(draft_id)
            version = f"{version}:{state.id}"
        page = action.position if action else 0
        if action and not self.verifies(action, supplied, version):
            return self.stale(draft_id)
        selected = ", ".join(preview.selected_platform_names) or (
            "каналы для этой новости не выбраны"
            if preview.development_channels
            else "подключите площадку"
            if review.draft.kind is MaterialKind.DEVELOPMENT
            else "площадки ещё не выбраны"
        )
        sections = [f"Площадки · {selected}"]
        sections.extend(
            f"{target.platform_name} · {language_name(target.language)}\n{target.url}"
            for target in preview.targets
        )
        if preview.source:
            sections.append(f"Оригинал · {preview.source.url}")
        if preview.tags:
            sections.append(" ".join(preview.tags))
        image_visible = preview.image is not None and (
            self.image_storage is not None and self.bot_token is not None
        )
        if preview.image is not None:
            if action is None and self.image_storage is not None and self.bot_token is not None:
                image = await get_draft_image(self.session, draft_id)
                if image is None or image.id != preview.image.id:
                    return self.stale(draft_id)
                content = await read_image(self.image_storage, image)
                await send_private_preview(self.bot_token, self.chat_id, content, image.media_type)
            if not image_visible:
                sections.append("Фото пока недоступно.")
            elif review.draft.kind is MaterialKind.EXTERNAL:
                sections.append("Фото входит в предпросмотр в Telegram.")
            else:
                sections.append("Фото в чате.")
        own = review.draft.kind is MaterialKind.OWN
        if preview.own_release is not None:
            scheduled = preview.own_release.scheduled_at
            sections.append(
                "Запрошена публикация сейчас."
                if preview.own_release.publish_now
                else "Пост в очереди."
            )
            missing = [
                language_name(language)
                for language, value in review.languages.items()
                if language != review.draft.language
                and value.state in {LanguageReviewState.MISSING, LanguageReviewState.STALE}
            ]
            if missing:
                sections.append(f"Ожидаем перевод ({', '.join(missing)}).")
        if scheduled is not None:
            zone = await self.zone()
            sections.append(f"Выпуск · {scheduled.astimezone(zone):%d.%m.%Y в %H:%M} ({zone.key})")
        elif preview.external_plan is not None:
            external = preview.external_plan
            if external.score is not None:
                sections.append(f"Оценка · {external.score}/30")
            if external.started:
                sections.append("Отправка началась. Результаты доступны в медиаплане.")
            elif (
                external.slot_at is not None
                and external.slot_until is not None
                and external.slot_until > self.now
            ):
                zone = await self.zone()
                sections.append(f"Выпуск · {external.slot_at.astimezone(zone):%d.%m.%Y в %H:%M}")
            else:
                sections.append("Пост ждёт отбора на выпуск.")
        elif preview.approval is not None and preview.approval.current:
            sections.append("Пост уже в очереди. Время и результат доступны в статусе отправки.")
        elif own and preview.own_release is None:
            sections.append("Выпуск · при первой возможности")
        ready = preview.own_release_ready if own else preview.texts_ready
        if preview.blocker is not None and not (ready and preview.blocker == "review_pending"):
            sections.append(
                "Все каналы этой новости исключены из медиаплана."
                if preview.development_channels and preview.blocker == "choose_destinations"
                else _BLOCKERS[preview.blocker]
            )
        if not ready and preview.blocker != "review_pending":
            sections.append("Сначала согласуйте тексты.")
        sections.extend(
            f"{language_name(language)}\n{item.title or ''}\n{item.text or ''}"
            for language, item in preview.languages.items()
        )
        tools = []
        if preview.destination_texts and preview.variants_allowed:
            tools.append(self.button("Текст по площадкам", "mvlist", draft_id))
        if review.draft.kind is MaterialKind.DEVELOPMENT:
            tools.append(self.button("Выбрать каналы", "targets", draft_id))
        else:
            tools.append(self.button("Выбрать площадки", "targets", draft_id))
        if review.draft.kind is MaterialKind.EXTERNAL:
            tools.append(self.button("Предпросмотр в Telegram", "render", draft_id))
        if preview.approval is not None and preview.approval.current:
            tools.append(self.button("Статус отправки", "status", draft_id))
        elif own and ready and preview.own_release is None:
            tools.append(self.button("Языки выпуска", "matlangs", draft_id))
            tools.append(self.button("Выбрать время", "time", draft_id))
        actions = []
        if (
            preview.external_plan is not None
            and preview.image is not None
            and preview.targets
            and not preview.external_plan.started
            and (
                not preview.external_plan.urgent
                or preview.external_plan.slot_until is None
                or preview.external_plan.slot_until <= self.now
            )
        ):
            actions.append(self.button("Опубликовать сейчас", "urgrel", draft_id, version=version))
        if not ready:
            actions.append(self.button("Тексты и факты", "reviews", draft_id))
        elif (
            (preview.approval is None or not preview.approval.current)
            and preview.own_release is None
            and image_visible
            and (
                preview.blocker is None
                or preview.blocker in _WAITING_FOR_ROUTE
                or (own and preview.blocker == "review_pending")
            )
        ):
            if own and preview.own_immediate_available:
                actions.append(
                    self.button(
                        "Опубликовать сейчас", "apnow", draft_id, version=preview.preview_token
                    )
                )
            actions.append(
                self.button(
                    "Опубликовать в очередь" if own else "Согласовать выпуск",
                    "aps" if state else "approve",
                    draft_id,
                    version=version,
                )
            )
        return self.pages(
            draft_id,
            "Предпросмотр выпуска",
            "\n\n".join(sections),
            page=page,
            operation="pvts" if state else "preview",
            version=version,
            actions=actions,
            tools=[
                tools,
                *report_controls(self, review),
                [self.button("Завершить обзор", "endreview", draft_id)],
            ],
        )

    async def telegram_preview(
        self,
        draft_id: UUID,
        *,
        action: DialogAction | None = None,
        supplied: str = "",
        page: int = 0,
    ) -> TelegramAnswer:
        preview = await self.preview(draft_id)
        draft = await get_draft(self.session, self.principal, draft_id)
        visible = preview.release_languages or (draft.language,)
        languages = [
            language
            for language in visible
            if language in preview.languages and preview.languages[language].text is not None
        ]
        if not languages and preview.languages[draft.language].text is not None:
            languages = [draft.language]
        if not languages:
            return self.message("Предпросмотр появится, когда будет готов текст.", draft=draft_id)
        if action is None:
            return self.message(
                "Выберите язык поста. Бот покажет пост в этом чате.",
                *language_page(
                    [
                        [
                            self.button(
                                language_name(language),
                                "showpost",
                                draft_id,
                                position,
                                version=preview.preview_token,
                            )
                        ]
                        for position, language in enumerate(languages)
                    ],
                    page,
                    lambda label, position: self.button(label, "render", draft_id, position),
                ),
                draft=draft_id,
            )
        if not self.verifies(action, supplied, preview.preview_token) or not (
            0 <= action.position < len(languages)
        ):
            return self.stale(draft_id)
        language = languages[action.position]
        item = preview.languages[language]
        assert item.text is not None
        post = render_telegram_post(
            title=item.title,
            text=item.text,
            source_url=preview.source.url if preview.source else None,
            tags=tuple(preview.tags),
            editorial_tag=DEFAULT_DEVELOPMENT_TAG
            if draft.kind is MaterialKind.DEVELOPMENT
            else None,
            has_photo=preview.image is not None,
        )
        back = [self.button("Предпросмотр в Telegram", "render", draft_id)]
        review = await get_review(self.session, self.principal, draft_id, lock=False)
        reply_markup = None
        if draft.kind is MaterialKind.EXTERNAL:
            actions = self.review_buttons(review) if review.stage is ReviewStage.ORIGINAL else []
            reply_markup = inline_keyboard(
                [
                    *[[action] for action in actions],
                    *report_controls(self, review),
                    [self.button("Тексты и факты", "reviews", draft_id)],
                ]
            )
        if review.decision is not None and review.decision.decision is ReviewDecision.ACCEPTED:
            back.append(self.button("К выпуску", "release", draft_id))
        if post is None:
            limit = (CAPTION_LIMIT if preview.image else TEXT_LIMIT).maximum
            return self.message(
                f"Telegram не принимает этот текст. Проверьте формат и лимит в {limit} символов.",
                [self.button("Изменить текст", "edit", draft_id)],
                back,
                draft=draft_id,
            )
        photo = None
        try:
            if preview.image is not None:
                image = await get_draft_image(self.session, draft_id)
                if image is None or image.id != preview.image.id:
                    return self.stale(draft_id)
                if self.image_storage is None or self.bot_token is None:
                    raise ImageStorageUnavailable("Хранилище фото недоступно")
                photo = TelegramPhoto(image.media_type, await read_image(self.image_storage, image))
            if self.bot_token is None:
                answer: TelegramAnswer = {
                    "method": post.method,
                    "chat_id": self.chat_id,
                    **post.parameters(),
                }
                if reply_markup is not None:
                    answer["reply_markup"] = reply_markup
                return answer
            await send_private_post_preview(
                self.bot_token, self.chat_id, post, photo=photo, reply_markup=reply_markup
            )
        except (EditorialBotTransportError, ImageStorageUnavailable):
            return self.message(
                "Не удалось показать пост. Попробуйте ещё раз.", back, draft=draft_id
            )
        return self.message("Предпросмотр отправлен в этот чат.", back, draft=draft_id)

    async def platforms(
        self, draft_id: UUID, page: int, *, action: DialogAction | None = None, supplied: str = ""
    ) -> TelegramAnswer:
        preview = await self.preview(draft_id)
        development = (await self.session.get_one(Draft, draft_id)).kind is MaterialKind.DEVELOPMENT
        version = _platform_version(preview)
        if action and not self.verifies(action, supplied, version):
            return self.stale(draft_id)
        if development:
            options = [
                ("✓ " if channel.included else "□ ")
                + f"{channel.platform_name} · {language_name(channel.language)}"
                for channel in preview.development_channels
            ]
        else:
            options = [
                ("✓ " if name in preview.selected_platform_names else "") + name
                for name in preview.available_platform_names
            ]
        start = page * 6
        if start and start >= len(options):
            return self.stale(draft_id)
        rows = [
            [
                self.button(
                    name,
                    "toggle",
                    draft_id,
                    index,
                    version=version,
                )
            ]
            for index, name in enumerate(options[start : start + 6], start=start)
        ]
        nav = []
        if page:
            nav.append(self.button("Назад", "targets", draft_id, page - 1))
        if start + 6 < len(options):
            nav.append(self.button("Далее", "targets", draft_id, page + 1))
        if nav:
            rows.append(nav)
        if not development and _route_options(preview):
            rows.append([self.button("Языковые аккаунты", "routes", draft_id)])
        rows.append([self.button("К предпросмотру", "release", draft_id)])
        return self.message(
            (
                "Каналы для этой новости. Нажмите канал, чтобы изменить выбор."
                if development
                else "Площадки выпуска\nНажмите название, чтобы изменить выбор."
            )
            if options
            else "Площадки ещё не подключены. Пост можно поставить в очередь.",
            *rows,
            draft=draft_id,
        )

    async def routes(self, draft_id: UUID, page: int) -> TelegramAnswer:
        preview = await self.preview(draft_id)
        options = _route_options(preview)
        start = page * 6
        if start and start >= len(options):
            return self.stale(draft_id)
        version = _route_version(preview)
        rows = [
            [
                self.button(
                    (
                        "✓ "
                        if str(option.destination_id) in preview.selected_automatic_routes
                        else ""
                    )
                    + f"{option.platform_name} · {language_name(option.language)}",
                    "pickroute",
                    draft_id,
                    index,
                    version=version,
                )
            ]
            for index, option in enumerate(options[start : start + 6], start)
        ]
        nav = []
        if page:
            nav.append(self.button("Назад", "routes", draft_id, page - 1))
        if start + 6 < len(options):
            nav.append(self.button("Далее", "routes", draft_id, page + 1))
        if nav:
            rows.append(nav)
        rows.append([self.button("К площадкам", "targets", draft_id)])
        return self.message(
            "Языковые аккаунты\nВыберите отдельные аккаунты или оставьте все доступные.",
            *rows,
            draft=draft_id,
        )

    async def tags(
        self, draft_id: UUID, page: int = 0, chosen: list[str] | None = None
    ) -> TelegramAnswer:
        draft = await get_draft(self.session, self.principal, draft_id)
        selected = draft.tags if chosen is None else chosen
        tags = list(
            await self.session.scalars(select(EditorialTag).order_by(EditorialTag.name_key))
        )
        full = len(selected) >= MAX_DRAFT_TAGS
        visible = list(selected) if full else [tag.name for tag in tags[page * 6 : page * 6 + 6]]
        flow = await self.begin(
            "tag_selection",
            draft=str(draft.id),
            version=draft.version,
            page=page,
            chosen=list(selected),
            options=list(visible),
        )
        buttons = [
            [
                self.button(
                    ("✓ " if tag in selected else "") + tag,
                    "tagpick",
                    flow,
                    index,
                    version=str(flow),
                )
            ]
            for index, tag in enumerate(visible)
        ]
        nav = []
        if page and not full:
            nav.append(self.button("Назад", "tagpage", flow, page - 1, version=str(flow)))
        if not full and (page + 1) * 6 < len(tags):
            nav.append(self.button("Далее", "tagpage", flow, page + 1, version=str(flow)))
        if nav:
            buttons.append(nav)
        if not selected or 2 <= len(selected) <= MAX_DRAFT_TAGS:
            buttons.append([self.button("Сохранить теги", "tagsave", flow, version=str(flow))])
        return self.message(
            f"Теги поста\nВыберите от 2 до {MAX_DRAFT_TAGS} тегов. "
            "Нажмите выбранный тег, чтобы снять его.\n"
            + ("Выбрано · " + " ".join(selected) if selected else "Теги пока не выбраны."),
            *buttons,
            draft=draft_id,
        )

    async def zone(self) -> ZoneInfo:
        quota = await read_external_quota(self.session, self.principal)
        return ZoneInfo(quota.timezone)

    async def time_entry(self, draft_id: UUID, *, reschedule: bool = False) -> TelegramAnswer:
        draft = await get_draft(self.session, self.principal, draft_id)
        if draft.kind != MaterialKind.OWN:
            return self.message("Этот материал выходит по правилам своей очереди.", draft=draft_id)
        preview = await self.preview(draft_id)
        if reschedule and (preview.approval is None or not preview.approval.current):
            return self.message("Сначала согласуйте выпуск.", draft=draft_id)
        zone = await self.zone()
        await self.begin(
            "time_entry",
            draft=str(draft_id),
            preview=preview.preview_token,
            reschedule=reschedule,
        )
        example = self.now.astimezone(zone).strftime("%d.%m.%Y")
        return self.message(
            f"Когда выпустить пост?\nОтправьте дату и время. Например, {example} 19:30.\n"
            f"Часовой пояс редакции · {zone.key}.",
            [self.button("Отмена", "cancel")],
            draft=draft_id,
        )

    async def status(self, draft_id: UUID) -> TelegramAnswer:
        entries = await list_automatic_deliveries(self.session, self.principal, draft_id)
        lines = []
        for entry in entries:
            status = _DELIVERY.get(
                entry.attempt_state or entry.job_state or "", "Готовится к выпуску"
            )
            if entry.rejection:
                status = REJECTION_MESSAGES[entry.rejection]
            lines.append(f"{entry.destination_url}\n{status}")
        try:
            schedule = await read_schedule(self.session, self.principal, draft_id, **self.adapters)
        except ScheduleNotFound:
            schedule = None
        buttons: list[list[dict[str, JsonValue]]] = [
            [cast(dict[str, JsonValue], {"text": "Открыть пост", "url": item.provider_reference})]
            for item in entries
            if item.attempt_state == "published"
            and item.provider_reference is not None
            and item.provider_reference.startswith("https://")
        ][:5]
        if schedule is not None:
            buttons.append([self.button("Управлять отправками", "mddeliver", draft_id)])
            if schedule.scheduled_at is not None:
                local = schedule.scheduled_at.astimezone(await self.zone())
                lines.insert(0, f"Запланировано · {local:%d.%m.%Y в %H:%M}")
            if (await get_draft(self.session, self.principal, draft_id)).kind == MaterialKind.OWN:
                buttons.append([self.button("Изменить время", "reschedule", draft_id)])
        return self.message(
            "Статус отправки\n\n" + ("\n\n".join(lines)[:3200] or "Отправка ещё не началась."),
            *buttons,
            draft=draft_id,
        )

    async def source_card(self, target: UUID, *, forwarded: bool) -> TelegramAnswer:
        authorize(self.principal, Action.PROCESS_INBOX)
        if forwarded:
            post = await self.session.get(ForwardedPost, target)
            if post is None:
                return self.message("Пересылка больше недоступна.")
            draft = await find_forwarded_draft(self.session, self.principal, post)
            if draft is not None and draft.deleted_at is not None:
                return self.message("Черновик по этой пересылке уже удалён.")
            if draft is None:
                await enqueue_forward_preparation(self.session, post, now=self.now)
            return forwarded_card(
                self.chat_id,
                post,
                self.now,
                draft.id if draft else None,
                self.button,
                preparation=await read_forward_preparation(self.session, post)
                if draft is None
                else None,
            )
        else:
            item = await get_editorial_source(self.session, target)
            if item.kind is not SourceKind.EXTERNAL:
                return self.message("Откройте новости разработки в медиаплане.")
            label, url = item.source_name, item.url
            candidates = await list_editorial_sources(
                self.session,
                limit=1,
                kind=SourceKind.EXTERNAL,
                revision_id=target,
                with_original=True,
            )
            if not candidates:
                return self.message("Материал больше недоступен во входящих.")
            candidate = candidates[0]
            if candidate.original_title:
                label += "\n\n" + candidate.original_title
            if candidate.original_text:
                label += "\n\n" + candidate.original_text[:1800]
            if candidate.article_title and candidate.article_title != candidate.original_title:
                label += "\n\n" + candidate.article_title
            if candidate.selection_reason and not candidate.preparation_stage:
                label += "\n\n" + candidate.selection_reason
            if candidate.candidate_status == "pending":
                rows = [
                    [
                        self.button("Согласовать оригинал", "take", target),
                        self.button("Отклонить", "skip", target),
                    ]
                ]
            elif candidate.preparation_stage:
                rows = []
                label += "\n\n" + (
                    "Задайте новый замысел в веб-редакторе."
                    if candidate.preparation_stage == "needs_editor"
                    else "Оригинал согласован. Идёт подготовка поста."
                )
            else:
                rows = [[self.button("Написать комментарий", "comments", target)]]
            if candidate.article_url and candidate.article_url != url:
                rows.insert(0, [{"text": "Открыть статью", "url": candidate.article_url}])
        if url:
            rows.insert(0, [{"text": "Открыть оригинал", "url": url}])
        rows.append([self.button("К входящим", "incoming")])
        return self.message(label, *rows)

    async def decide(
        self,
        draft_id: UUID,
        version: str,
        *,
        reject: bool,
        reason: str | None,
        include_fact_citations: bool | None = None,
    ) -> TelegramAnswer:
        snapshot = await get_review(self.session, self.principal, draft_id, lock=False)
        if version != snapshot.review_token:
            return self.stale(draft_id)
        decided = await decide_review(
            self.session,
            self.principal,
            draft_id,
            expected_version=snapshot.draft.version,
            expected_review_token=version,
            decision=ReviewDecision.REJECTED if reject else ReviewDecision.ACCEPTED,
            reason=reason,
            include_fact_citations=include_fact_citations,
            ranked_external=self.ranked_external,
        )
        finalized = await finalize_ranked_review(
            self.session, self.principal, decided, **self.adapters
        )
        await self.clear()
        if reject:
            notice = "Текст возвращён на доработку."
        elif snapshot.stage == ReviewStage.ORIGINAL:
            notice = (
                "Комментарий утверждён."
                if snapshot.draft.kind is MaterialKind.EXTERNAL
                else "Оригинал утверждён."
            )
            if self.ranked_external and snapshot.draft.kind is MaterialKind.EXTERNAL:
                notice += " Переводы начнутся после назначения времени."
            elif snapshot.draft.kind is MaterialKind.OWN:
                notice += " Выберите языки и способ публикации."
            elif any(language != snapshot.draft.language for language in snapshot.languages):
                notice += " Готовим переводы для языков выпуска."
        elif finalized is not None:
            notice = "Тексты утверждены. Пост готов к выпуску."
        else:
            notice = "Тексты утверждены. Согласуйте выпуск в предпросмотре."
        answer = await self.draft_card(draft_id, notice)
        if finalized is not None and finalized[1]:
            self.session.info[URGENT_APPROVAL] = finalized[0].id
        return answer

    async def material(self, draft_id: UUID, page: int = 0) -> TelegramAnswer:
        draft = await get_draft(self.session, self.principal, draft_id)
        if draft.kind != MaterialKind.EXTERNAL:
            return self.stale(draft_id)
        current = draft.material_language.base if draft.material_language is not None else None
        rows = [
            [
                self.button(
                    ("✓ " if current == language else "") + language_name(language),
                    "matlang",
                    draft_id,
                    index,
                    version=str(draft.version),
                )
            ]
            for index, language in enumerate(_material_languages(draft))
        ]
        rows = language_page(
            rows, page, lambda label, position: self.button(label, "material", draft_id, position)
        )
        rows.append([self.button("Указать ссылку на статью", "article", draft_id)])
        if draft.material_language is not None:
            rows.append([self.button("Языки выпуска", "matlangs", draft_id)])
        return self.message(
            "Язык оригинала\nВыберите язык материала, на который ведёт пост.",
            *rows,
            draft=draft_id,
        )

    async def set_material(
        self, draft_id: UUID, version: int, *, language: str | None, link: str | None
    ) -> None:
        draft = await get_draft(self.session, self.principal, draft_id, lock=False)
        allowed = material_audiences(
            MaterialLanguage(language) if language else None,
            tuple(map(Language, draft.working_languages)),
        )
        selected = [
            code
            for code in draft.release_languages or ()
            if code in {item.value for item in allowed}
        ]
        data = MaterialInput.model_validate(
            {
                "material_language": language,
                "article_url": link,
                "release_languages": selected or None,
            }
        )
        await configure_material(
            self.session,
            self.principal,
            draft_id,
            expected_version=version,
            material=data.material(),
        )

    async def material_languages(self, draft_id: UUID, page: int = 0) -> TelegramAnswer:
        draft = await get_draft(self.session, self.principal, draft_id)
        allowed = available_release_languages(draft)
        if not allowed:
            return await self.material(draft_id)
        selected = set(draft.release_languages or (language.value for language in allowed))
        rows = [
            [
                self.button(
                    ("✓ " if language.value in selected else "") + language_name(language),
                    "matpick",
                    draft_id,
                    index,
                    version=str(draft.version),
                )
            ]
            for index, language in enumerate(allowed)
        ]
        rows = language_page(
            rows, page, lambda label, position: self.button(label, "matlangs", draft_id, position)
        )
        rows.append([self.button("К черновику", "draft", draft_id)])
        return self.message("Языки выпуска", *rows, draft=draft_id)

    async def pick_material_language(self, draft: Draft, position: int) -> TelegramAnswer:
        allowed = available_release_languages(draft)
        if position >= len(allowed):
            return self.stale(draft.id)
        language = allowed[position]
        selected = set(draft.release_languages or (item.value for item in allowed))
        if language.value in selected:
            selected.remove(language.value)
        else:
            selected.add(language.value)
        if not selected:
            return self.message("Выберите хотя бы один язык выпуска.", draft=draft.id)
        await set_release_languages(
            self.session,
            self.principal,
            draft.id,
            version=draft.version,
            selected=tuple(item for item in allowed if item in selected),
        )
        return await self.material_languages(draft.id)

    async def callback(self, supplied: str) -> TelegramAnswer:
        try:
            action = DialogAction.parse(supplied)
        except ValueError:
            return self.stale()
        name, target, page = action.operation, action.target, action.position
        native_callback = _NATIVE_CALLBACKS.get(name[:2])
        if native_callback is not None:
            return await native_callback(self, action, supplied)
        if name.startswith("ct") or name in {
            "tagpick",
            "tagpage",
            "tagsave",
            "saveinput",
            "confirmtime",
            "searchpage",
        }:
            return await self.input_callback(action, supplied)
        if target is not None and name in {
            "review",
            "facts",
            "factslist",
            "accept",
            "warn",
            "reject",
            "preview",
            "pvts",
            "approve",
            "apnow",
            "aps",
            "urgrel",
            "toggle",
            "pickroute",
            "showpost",
            "matlang",
            "matpick",
            "editlang",
            "handoff",
            "askdelete",
            "deldraft",
        }:
            return await self.draft_callback(action, supplied)
        if not self.verifies(action, supplied):
            return self.stale()
        await self.clear()
        if name in {"home", "cancel"}:
            return home(self.principal, self.button)
        if name in ACTION_SECTIONS:
            return await self.open_section(ACTION_SECTIONS[name], page)
        if name in native_workspace.POST_TABS or name in native_workspace.BOARDS:
            return await native_workspace.post_tab(self, name, page)
        if name == "new":
            return await self.composition.start("own")
        if name == "drafts":
            return await drafts(self.session, self.principal, page=page, button=self.button)
        if name == "approvals":
            return await self.open_section(name, page)
        if name == "search":
            await self.begin("search_entry")
            return self.message(
                "Напишите слово или часть заголовка.", [self.button("Отмена", "cancel")]
            )
        if name == "plan":
            return await plan(
                self.session,
                self.principal,
                platform_id=action.target,
                page=page,
                button=self.button,
                **self.adapters,
            )
        if name in {"incoming", "forwards"}:
            return await incoming(
                self.session,
                self.principal,
                section=cast(IncomingSection, name),
                page=page,
                button=self.button,
            )
        if name in {"dev", "ext"}:
            return await queues(
                self.session,
                self.principal,
                section=cast(QueueSection, name),
                page=page,
                button=self.button,
            )
        if target is None:
            return self.stale()
        if name == "endreview":
            await end_review_session(self.session, self.principal, target, self.principal.actor_id)
            return self.message("Обзор завершён.", [self.button("К черновикам", "drafts")])
        if name in {"draft", "reviews", "release"}:
            if (busy := await self.start_review(target)) is not None:
                return busy
            if name == "draft":
                return await self.draft_card(target)
            if name == "reviews":
                return await self.review_card(target)
            return await self.publication_card(target, review_locked=True)
        if name in {"candidate", "forward"}:
            return await self.source_card(target, forwarded=name == "forward")
        if name in {"take", "skip"}:
            await decide_external_candidate(
                self.session, self.principal, target, "accepted" if name == "take" else "rejected"
            )
            if name == "take":
                return self.message(
                    "Оригинал согласован. После подготовки согласуйте пост к публикации.",
                    [self.button("К входящим", "incoming")],
                )
            return self.message("Материал отклонён.", [self.button("К входящим", "incoming")])
        if name == "commentf":
            post = await get_forwarded_post_for_comment(
                self.session, self.principal, target, now=self.now
            )
            draft = await find_forwarded_draft(self.session, self.principal, post)
            if draft is not None:
                return await self.draft_card(draft.id)
            return await self.composition.start("forward", target)
        if name == "comments":
            return await self.composition.start("external", target)
        if name == "render":
            return await self.telegram_preview(target, page=page)
        if name == "targets":
            return await self.platforms(target, page)
        if name == "routes":
            return await self.routes(target, page)
        if name == "status":
            return await self.status(target)
        if name in {"time", "reschedule"}:
            return await self.time_entry(target, reschedule=name == "reschedule")
        if name == "tags":
            return await self.tags(target)
        if name == "material":
            return await self.material(target, page)
        if name == "matlangs":
            return await self.material_languages(target, page)
        if name == "proof":
            state = await request_manual_fact_check(self.session, self.principal, target)
            notice = (
                "Проверка фактов поставлена в очередь."
                if state == "queued"
                else "Факты уже проверены."
            )
            return await self.draft_card(target, notice)
        return await self.start_draft_input(name, target, page)

    async def start_draft_input(self, name: str, draft_id: UUID, page: int = 0) -> TelegramAnswer:
        draft = await get_draft_for_edit(self.session, self.principal, draft_id)
        if name == "edit":
            snapshot = await get_review(self.session, self.principal, draft_id)
            rows = [
                [
                    self.button(
                        language_name(language),
                        "editlang",
                        draft_id,
                        index,
                        version=str(draft.version),
                    )
                ]
                for index, language in enumerate(map(Language, draft.working_languages))
                if language in snapshot.languages
                and (language == draft.language or permits(self.principal, Action.EDIT_CONTENT))
            ]
            rows = language_page(
                rows, page, lambda label, position: self.button(label, "edit", draft_id, position)
            )
            return self.message("Какой текст изменить?", *rows, draft=draft_id)
        if name == "photo" and draft.kind is not MaterialKind.DEVELOPMENT:
            await self.begin("photo_entry", draft=str(draft_id), version=draft.version)
            return self.message(
                "Пришлите фото в формате JPEG или PNG.", [self.button("Отмена", "cancel")]
            )
        if name == "article" and draft.kind == MaterialKind.EXTERNAL:
            await self.begin("article_entry", draft=str(draft_id), version=draft.version)
            return self.message("Отправьте ссылку на статью.", [self.button("Отмена", "cancel")])
        return self.stale(draft_id)

    async def draft_callback(self, action: DialogAction, supplied: str) -> TelegramAnswer:
        name, target, position = action.operation, action.target, action.position
        assert target is not None
        if name in {"askdelete", "deldraft"}:
            authorize(self.principal, Action.CREATE_CONTENT)
            draft = await get_draft(self.session, self.principal, target, lock=False)
            version = str(draft.version)
            if not self.verifies(action, supplied, version):
                return self.stale(target)
            if name == "askdelete":
                release = (await draft_release_states(self.session, [draft]))[target]
                if release.deletion_blocker:
                    return self.message(release.deletion_blocker)
                titles = await current_original_titles(self.session, {target})
                title = titles.get(target)
                label = f"«{title}»" if title else "без заголовка"
                return self.message(
                    f"Удалить черновик {label} и все его переводы?\n\n"
                    "Приложение отменит отправки, которые ещё не начались. "
                    "Прежние публикации сохранятся.",
                    [self.button("Подтвердить удаление", "deldraft", target, version=version)],
                    [self.button("Отмена", "draft", target)],
                )
            await delete_draft(self.session, self.principal, target, version=draft.version)
            await self.clear()
            return self.message("Черновик удалён.", [self.button("К черновикам", "drafts")])
        if name == "handoff":
            draft = await get_draft(self.session, self.principal, target, lock=False)
            if not self.verifies(action, supplied, str(draft.version)):
                return self.stale(target)
            await request_editor_review(self.session, self.principal, target, version=draft.version)
            await self.clear()
            return await self.draft_card(target, "Черновик передан редактору.")
        if name == "review":
            return await self.review_card(target, action=action, supplied=supplied)
        if name in {"facts", "factslist"}:
            snapshot = await get_review(self.session, self.principal, target, lock=False)
            if not self.verifies(action, supplied, snapshot.review_token):
                return self.stale(target)
            return (
                render_report(self, snapshot, position)
                if name == "facts"
                else render_report(self, snapshot, 0, language_list_page=position)
            )
        if name == "showpost":
            return await self.telegram_preview(target, action=action, supplied=supplied)
        if name in {"accept", "warn", "reject"}:
            snapshot = await get_review(self.session, self.principal, target, lock=False)
            version = snapshot.review_token
            if not self.verifies(action, supplied, version) or position not in (0, 1, 2):
                return self.stale(target)
            include_fact_citations = {0: None, 1: True, 2: False}[position]
            if name == "accept" or (
                name == "warn"
                and (
                    include_fact_citations is False
                    or (include_fact_citations is None and not snapshot.include_fact_citations)
                )
            ):
                return await self.decide(
                    target,
                    version,
                    reject=False,
                    reason=None,
                    include_fact_citations=include_fact_citations,
                )
            await self.begin(
                "reason",
                draft=str(target),
                review=version,
                reject=name == "reject",
                include_fact_citations=include_fact_citations,
            )
            return self.message(
                "Напишите причину решения.", [self.button("Отмена", "cancel")], draft=target
            )
        if name in {"matlang", "matpick", "editlang"}:
            draft = await get_draft(self.session, self.principal, target, lock=False)
            if not self.verifies(action, supplied, str(draft.version)):
                return self.stale(target)
            if name == "editlang":
                if position >= len(draft.working_languages):
                    return self.stale(target)
                return await self.composition.start(
                    "edit", target, Language(draft.working_languages[position]), draft.version
                )
            if name == "matpick":
                return await self.pick_material_language(draft, position)
            choices = _material_languages(draft)
            if position >= len(choices) or draft.kind != MaterialKind.EXTERNAL:
                return self.stale(target)
            await self.set_material(
                target, draft.version, language=choices[position], link=draft.article_url
            )
            return await self.draft_card(target, "Язык материала сохранён.")

        preview = await self.preview(target, for_display=False)
        if name == "pickroute":
            options = _route_options(preview)
            if not self.verifies(action, supplied, _route_version(preview)) or position >= len(
                options
            ):
                return self.stale(target)
            option = options[position]
            routes = {
                UUID(key): UUID(value) for key, value in preview.selected_automatic_routes.items()
            }
            if option.destination_id in routes:
                del routes[option.destination_id]
            else:
                routes[option.destination_id] = option.route_id
            await set_selection(
                self.session,
                self.principal,
                target,
                SelectionInput(
                    expected_version=preview.selection_version,
                    platform_names=frozenset(preview.selected_platform_names),
                    automatic_routes=routes,
                ),
                **self.adapters,
            )
            return await self.routes(target, position // 6)
        if name == "toggle":
            if not self.verifies(action, supplied, _platform_version(preview)):
                return self.stale(target)
            if preview.development_channels:
                if position >= len(preview.development_channels):
                    return self.stale(target)
                channel = preview.development_channels[position]
                await set_development_channel(
                    self.session,
                    self.principal,
                    target,
                    channel.destination_id,
                    included=not channel.included,
                )
                return await self.platforms(target, position // 6)
            if position >= len(preview.available_platform_names):
                return self.stale(target)
            names = set(preview.selected_platform_names)
            selected = preview.available_platform_names[position]
            if selected in names:
                names.remove(selected)
            else:
                names.add(selected)
            routes = {
                item.destination_id: UUID(
                    preview.selected_automatic_routes[str(item.destination_id)]
                )
                for item in preview.targets
                if item.platform_name in names
                and str(item.destination_id) in preview.selected_automatic_routes
            }
            await set_selection(
                self.session,
                self.principal,
                target,
                SelectionInput(
                    expected_version=preview.selection_version,
                    platform_names=frozenset(names),
                    automatic_routes=routes,
                ),
                **self.adapters,
            )
            return await self.platforms(target, position // 6)
        state = None
        scheduled = None
        version = preview.preview_token
        if name in {"pvts", "aps"}:
            state = await current_input(self.session, self.principal.actor_id, now=self.now)
            if (
                state is None
                or state.action != "scheduled_preview"
                or state.data.get("draft") != str(target)
                or state.data.get("preview") != version
            ):
                return self.stale(target)
            scheduled = datetime.fromisoformat(str(state.data["scheduled"]))
            version = f"{version}:{state.id}"
        if not self.verifies(action, supplied, version):
            return self.stale(target)
        if name in {"preview", "pvts"}:
            return await self.publication_card(
                target, action=action, supplied=supplied, scheduled=scheduled, state=state
            )
        if name == "urgrel":
            review = await get_review(self.session, self.principal, target)
            await reserve_urgent_external(
                self.session, review.draft, adapter_keys=self.adapters["automatic_adapter_keys"]
            )
            finalized = await finalize_ranked_review(
                self.session, self.principal, review, **self.adapters
            )
            answer = await self.publication_card(target)
            if finalized is not None and finalized[1]:
                self.session.info[URGENT_APPROVAL] = finalized[0].id
            return answer
        immediate = name == "apnow"
        result = await approve(
            self.session,
            self.principal,
            target,
            expected_preview_token=preview.preview_token,
            scheduled_at=scheduled,
            publish_now=immediate,
            **self.adapters,
        )
        if immediate and isinstance(result, ApprovalView):
            self.session.info[URGENT_APPROVAL] = result.id
        await end_review_session(self.session, self.principal, target, self.principal.actor_id)
        await self.clear()
        notice = "Запрошена публикация сейчас." if immediate else "Пост в очереди."
        if preview.blocker is not None and preview.blocker in _WAITING_FOR_ROUTE:
            notice += " " + _BLOCKERS[preview.blocker]
        return await self.draft_card(target, notice)

    async def input_callback(self, action: DialogAction, supplied: str) -> TelegramAnswer:
        state = await current_input(self.session, self.principal.actor_id, now=self.now)
        if (
            state is None
            or action.target != state.id
            or not self.verifies(action, supplied, str(state.id))
        ):
            return self.stale()
        name = action.operation
        if state.action.startswith("compose_"):
            if not name.startswith("ct"):
                return self.stale()
            try:
                async with self.session.begin_nested():
                    result = await self.composition.callback(state, action, supplied)
            except ForwardedDraftExists as error:
                return self.message(
                    "Другой редактор уже сохранил комментарий к этому материалу.",
                    draft=error.draft_id,
                )
            notice = "Черновик сохранён."
            if state.data.get("kind") == "forward":
                notice = "Комментарий сохранён. Проверка фактов в очереди."
            return await self.draft_card(result.id, notice) if isinstance(result, Draft) else result
        if state.action == "search_results" and name == "searchpage":
            return await self.search_results(state, action.position)
        if "draft" not in state.data:
            return self.stale()
        draft_id = UUID(str(state.data["draft"]))
        if state.action == "tag_selection" and name in {"tagpick", "tagpage", "tagsave"}:
            draft = await get_draft(self.session, self.principal, draft_id, lock=False)
            if draft.version != state.data["version"]:
                return self.stale(draft_id)
            chosen = _saved_list(state.data["chosen"]).copy()
            page = int(str(state.data["page"]))
            if name == "tagpick":
                options = _saved_list(state.data["options"])
                if action.position >= len(options):
                    return self.stale(draft_id)
                tag = options[action.position]
                if tag in chosen:
                    chosen.remove(tag)
                elif len(chosen) < MAX_DRAFT_TAGS:
                    chosen.append(tag)
                return await self.tags(draft_id, page, chosen)
            if name == "tagpage":
                return await self.tags(draft_id, action.position, chosen)
            await set_draft_tags(
                self.session,
                self.principal,
                draft_id,
                TagSelection(version=draft.version, tags=chosen),
            )
            await self.clear()
            return await self.draft_card(draft_id, "Теги сохранены.")
        if name == "saveinput":
            return await self.save_input(state, draft_id)
        if name == "confirmtime" and state.action == "confirm_time":
            preview = await self.preview(draft_id, for_display=False)
            if (
                state.data["preview"] != preview.preview_token
                or preview.approval is None
                or not preview.approval.current
            ):
                return self.stale(draft_id)
            await set_schedule(
                self.session,
                self.principal,
                draft_id,
                ScheduleInput(
                    approval_id=preview.approval.id,
                    scheduled_at=datetime.fromisoformat(str(state.data["scheduled"])),
                ),
                **self.adapters,
            )
            await self.clear()
            return await self.draft_card(draft_id, "Время выпуска сохранено.")
        return self.stale(draft_id)

    async def save_input(self, state: EditorialBotInput, draft_id: UUID) -> TelegramAnswer:
        if state.action == "reason":
            citations = state.data.get("include_fact_citations")
            return await self.decide(
                draft_id,
                str(state.data["review"]),
                reject=state.data["reject"] is True,
                reason=str(state.data["value"]),
                include_fact_citations=citations if isinstance(citations, bool) else None,
            )
        if state.action == "article_entry":
            draft = await get_draft(self.session, self.principal, draft_id, lock=False)
            await self.set_material(
                draft_id,
                int(str(state.data["version"])),
                language=draft.material_language.value if draft.material_language else None,
                link=str(state.data["value"]),
            )
            await self.clear()
            return await self.material(draft_id)
        if state.action != "photo_entry":
            return self.stale(draft_id)
        if self.bot_token is None or self.image_storage is None:
            return self.message("Хранилище фото сейчас недоступно.", draft=draft_id)
        draft = await get_draft_for_edit(self.session, self.principal, draft_id)
        if draft.version != state.data["version"]:
            return self.stale(draft_id)
        content, media_type = await read_telegram_photo(self.bot_token, str(state.data["value"]))
        await attach_image(
            self.session,
            self.image_storage,
            draft,
            version=draft.version,
            actor_id=self.principal.actor_id,
            content=content,
            media_type=media_type,
        )
        await self.clear()
        return await self.draft_card(draft_id, "Фото сохранено.")

    async def receive(self, text: str | None, photo_id: str | None) -> TelegramAnswer:
        text = text.strip() if text else None
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text and photo_id is None else ""
        if command.startswith("/") and command[1:] in COMMANDS:
            await self.clear()
            return await self.open_section(command[1:])
        if command in {
            "/start",
            "/help",
            "/menu",
            "/cancel",
            "/new",
            "/drafts",
            "/incoming",
            "/plan",
            "/queues",
        }:
            await self.clear()
            if command == "/new":
                return await self.composition.start("own")
            if command == "/drafts":
                return await drafts(self.session, self.principal, page=0, button=self.button)
            if command == "/incoming":
                return await incoming(
                    self.session, self.principal, section="incoming", page=0, button=self.button
                )
            if command in {"/plan", "/queues"}:
                return await plan(
                    self.session, self.principal, page=0, button=self.button, **self.adapters
                )
            return home(self.principal, self.button)

        state = await current_input(self.session, self.principal.actor_id, now=self.now)
        if state is None:
            return home(self.principal, self.button)
        if self.update_id <= int(str(state.data.get("after", 0))):
            return self.message("Это сообщение относится к предыдущему шагу.")
        native_input = _NATIVE_INPUTS.get(state.action[:3])
        if native_input is not None:
            return await native_input(self, state, text)
        if state.action.startswith("compose_"):
            return await self.composition.receive(state, text, photo_id)
        if state.action in {"search_entry", "search_results"}:
            if text is None or len(text) > 120:
                return self.message("Введите часть заголовка до 120 символов.")
            await self.begin("search_results", query=text)
            search = await current_input(self.session, self.principal.actor_id, now=self.now)
            assert search is not None
            return await self.search_results(search, 0)
        if "draft" not in state.data:
            return self.stale()
        target = UUID(str(state.data["draft"]))
        if state.action == "time_entry" and text:
            return await self.receive_time(state, target, text)
        if state.action == "photo_entry" and photo_id:
            value = photo_id
            prompt = "Сохранить присланное фото?"
        elif state.action in {"reason", "article_entry"} and text:
            value = text
            prompt = "Сохранить этот ответ?\n\n" + text[:2400]
        else:
            return self.message(
                "Продолжите кнопками на предыдущем экране или вернитесь в меню.",
                [self.button("Отмена", "cancel")],
                draft=target,
            )
        flow = await self.begin(state.action, **{**state.data, "value": value})
        return self.message(
            prompt,
            [
                self.button("Сохранить", "saveinput", flow, version=str(flow)),
                self.button("Отмена", "cancel"),
            ],
        )

    async def search_results(self, state: EditorialBotInput, page: int) -> TelegramAnswer:
        def search_button(
            label: str, operation: str, target: UUID | None, position: int
        ) -> dict[str, JsonValue]:
            if operation == "searchpage":
                return self.button(label, operation, state.id, position, version=str(state.id))
            return self.button(label, operation, target, position)

        return await drafts(
            self.session,
            self.principal,
            page=page,
            button=search_button,
            search=str(state.data["query"]),
        )

    async def receive_time(
        self, state: EditorialBotInput, draft_id: UUID, text: str
    ) -> TelegramAnswer:
        zone = await self.zone()
        try:
            local = datetime.strptime(text, "%d.%m.%Y %H:%M")
        except ValueError:
            return self.message(
                "Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ.",
                [self.button("Отмена", "cancel")],
            )
        first = local.replace(tzinfo=zone, fold=0)
        second = local.replace(tzinfo=zone, fold=1)
        if first.utcoffset() != second.utcoffset():
            return self.message(
                "Выберите другое время. В этот час меняется часовой пояс.",
                [self.button("Отмена", "cancel")],
            )
        moment = first.astimezone(UTC)
        if moment <= self.now:
            return self.message(
                "Это время прошло. Введите дату и время в будущем.",
                [self.button("Отмена", "cancel")],
            )
        if state.data.get("reschedule"):
            flow = await self.begin(
                "confirm_time", **{**state.data, "scheduled": moment.isoformat()}
            )
            return self.message(
                f"Перенести выпуск на {first:%d.%m.%Y в %H:%M} ({zone.key})?",
                [
                    self.button("Подтвердить время", "confirmtime", flow, version=str(flow)),
                    self.button("Отмена", "cancel"),
                ],
            )
        await self.begin("scheduled_preview", **{**state.data, "scheduled": moment.isoformat()})
        current = await current_input(self.session, self.principal.actor_id, now=self.now)
        return await self.publication_card(draft_id, scheduled=moment, state=current)


def build_command_handler(
    webhook_secret: SecretStr | None,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter],
    image_storage: ImageStorage | None = None,
    bot_token: SecretStr | None = None,
    control_adapter_keys: Set[str] = frozenset(),
    control_validators: Mapping[str, ControlValidator] | None = None,
    controls_without_lookup: Set[str] = frozenset(),
    refresh_adapters: Callable[[], Awaitable[None]] | None = None,
    ranked_external: bool = False,
    public_origin: str | None = None,
    audience: AudienceOverview | None = None,
) -> CommandHandler | None:
    if webhook_secret is None:
        return None
    secret = webhook_secret.get_secret_value().encode()

    async def handle(
        session: AsyncSession, principal: Principal, update: TelegramUpdate
    ) -> TelegramAnswer | None:
        callback, message, update_id = (
            update.get("callback_query"),
            update.get("message"),
            update.get("update_id"),
        )
        if type(update_id) is not int:
            return None
        message_id = message.get("message_id") if isinstance(message, dict) else None
        dialog = _Dialog(
            session,
            principal,
            update_id,
            secret=secret,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
            image_storage=image_storage,
            bot_token=bot_token,
            control_adapter_keys=control_adapter_keys,
            control_validators=control_validators,
            controls_without_lookup=controls_without_lookup,
            refresh_adapters=refresh_adapters,
            incoming_message_id=message_id if type(message_id) is int and message_id > 0 else None,
            ranked_external=ranked_external,
            public_origin=public_origin,
            audience=audience,
        )
        await lock_editorial_input(session, principal.actor_id)
        try:
            async with session.begin_nested():
                if isinstance(callback, dict) and isinstance(data := callback.get("data"), str):
                    return await dialog.callback(data)
                if isinstance(message, dict):
                    text = message.get("text") or message.get("caption")
                    return await dialog.receive(
                        text if isinstance(text, str) else None, _photo_id(message)
                    )
        except (
            DraftConflict,
            DraftNotFound,
            InvalidPlatformAccount,
            PlatformAccountUnavailable,
            PlatformNotFound,
            PublicationConflict,
            ScheduleNotFound,
            AuthorizationError,
            SourceConflict,
            SourceNotFound,
            SourcePermissionDenied,
        ) as error:
            return dialog.message(_friendly_conflict(str(error)))
        except HTTPException as error:
            return dialog.message(_friendly_conflict(str(error.detail)))
        except (EditorialBotTransportError, ImageStorageUnavailable):
            return dialog.message("Не удалось открыть фото. Попробуйте ещё раз.")
        except (ValidationError, ValueError, OverflowError, OSError):
            return dialog.message("Проверьте введённые данные и повторите действие.")
        return None

    return handle


def _friendly_conflict(detail: str) -> str:
    if _IDENTIFIERS.search(detail) or any(
        word in detail.casefold() for word in (" id", "верси", "ревизи", "токен", "uid")
    ):
        return "Карточка изменилась. Откройте её снова через меню."
    return detail


def _photo_id(message: dict[str, JsonValue]) -> str | None:
    photos = message.get("photo")
    if isinstance(photos, list):
        for item in reversed(photos):
            if isinstance(item, dict) and isinstance(file_id := item.get("file_id"), str):
                return file_id
    document = message.get("document")
    if isinstance(document, dict) and document.get("mime_type") in ("image/jpeg", "image/png"):
        file_id = document.get("file_id")
        return file_id if isinstance(file_id, str) else None
    return None
