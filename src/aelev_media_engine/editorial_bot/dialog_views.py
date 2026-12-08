from __future__ import annotations

from collections.abc import Callable, Mapping, Set
from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import pycld2  # type: ignore[import-untyped]
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Language, MaterialKind
from aelev_media_engine.editorial.queues import (
    QueueState,
    read_development_queue,
    read_external_queue,
)
from aelev_media_engine.editorial.review_presence import list_review_presence
from aelev_media_engine.editorial.service import (
    current_original_titles,
    external_expires_at,
    list_drafts,
)
from aelev_media_engine.editorial_bot.intake import list_forwarded_posts
from aelev_media_engine.editorial_bot.menu import SECTION_ACTIONS, SECTIONS, visible_sections
from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.external_quota import read_external_quota
from aelev_media_engine.publication.media_plan import PlanEntry, plan_platforms, read_media_plan
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    permits,
)
from aelev_media_engine.sources.editorial import list_editorial_sources
from aelev_media_engine.sources.schemas import SourceKind

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.forward_preparation import ForwardPreparationState
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer

type ButtonFactory = Callable[[str, str, UUID | None, int], dict[str, JsonValue]]
type ButtonRows = list[list[dict[str, JsonValue]]]
LANGUAGE_PAGE_SIZE = 8
type IncomingSection = Literal["incoming", "forwards", "manual"]
type QueueSection = Literal["dev", "ext"]

_PAGE_SIZE = 5
LANGUAGE_LABELS = {
    Language.RU: "Русский",
    Language.EN: "Английский",
    Language.SR_LATN: "Сербский латиницей",
    Language.SR: "Сербский",
}
_LANGUAGE_NAMES = {tag: name.title() for name, tag in pycld2.LANGUAGES}


def language_name(language: Language) -> str:
    if language in LANGUAGE_LABELS:
        return LANGUAGE_LABELS[language]
    name = _LANGUAGE_NAMES.get(language.base)
    return f"{name} ({language})" if name else str(language)


def language_choices() -> tuple[Language, ...]:
    choices = set(LANGUAGE_LABELS)
    for tag in _LANGUAGE_NAMES:
        try:
            choices.add(Language(tag))
        except ValueError:
            continue
    return tuple(sorted(choices, key=language_name))


def language_page(
    rows: ButtonRows, page: int, navigation: Callable[[str, int], dict[str, JsonValue]]
) -> ButtonRows:
    start = page * LANGUAGE_PAGE_SIZE
    end = start + LANGUAGE_PAGE_SIZE
    visible = rows[start:end]
    controls = []
    if page:
        controls.append(navigation("Предыдущие языки", page - 1))
    if end < len(rows):
        controls.append(navigation("Следующие языки", page + 1))
    if controls:
        visible.append(controls)
    return visible


MATERIAL_LABELS = {
    MaterialKind.OWN: "Свой пост",
    MaterialKind.EXTERNAL: "Внешний материал",
    MaterialKind.DEVELOPMENT: "Новость разработки",
}
_QUEUE_LABELS = {
    QueueState.PREPARATION_PENDING: "Готовится",
    QueueState.PREPARATION_FAILED: "Ошибка подготовки",
    QueueState.FILTERED_OUT: "Пропущено после отбора",
    QueueState.NOT_SELECTED: "Ждёт оценки",
    QueueState.REVIEW_PENDING: "Ждёт проверки",
    QueueState.REVIEWED: "Тексты согласованы",
    QueueState.REJECTED: "Отклонено редактором",
    QueueState.RELEASE_STARTED: "Выпуск начался",
    QueueState.EXPIRED: "Срок публикации прошёл",
    QueueState.DATE_UNKNOWN: "Дата оригинала неизвестна",
    QueueState.FUTURE: "Дата оригинала ещё не наступила",
    QueueState.SOURCE_UNAVAILABLE: "Источник недоступен",
}
_PLAN_BLOCK_LABELS = {
    "approval_stale": "Проверьте обновлённый пост",
    "automatic_route_unavailable": "Ждёт готового маршрута",
    "choose_destinations": "Ждёт выбора площадок",
    "development_head_pending": "Ждёт более ранней новости",
    "development_import_pending": "Ждёт импорта ченджлога",
    "duplicate_destinations": "Проверьте совпадающие адреса площадок",
    "expired": "Срок публикации прошёл",
    "expires_before_slot": "Срок пройдёт до ближайшего выпуска",
    "external_rank_pending": "Ждёт оценки",
    "external_selection_pending": "Ждёт отбора на выпуск",
    "material_language_required": "Укажите язык оригинала",
    "missing_source_date": "Дата оригинала неизвестна",
    "paused": "Выпуск на паузе",
    "quota_unavailable": "Ждёт свободного места в плане",
    "review_pending": "Ждёт согласования текстов",
    "source_not_current": "Источник изменился",
    "source_unavailable": "Источник недоступен",
    "unavailable_platforms": "Выбранные площадки недоступны",
}
_PLAN_STATUS = {"started": "Выпуск начался", "scheduled": "В расписании", "forecast": "Прогноз"}


def inline_keyboard(rows: ButtonRows) -> JsonValue:
    keyboard: list[JsonValue] = []
    for row in rows:
        cells: list[JsonValue] = list(row)
        keyboard.append(cells)
    return {"inline_keyboard": keyboard}


def reply(chat_id: int, text: str, rows: ButtonRows) -> TelegramAnswer:
    answer: TelegramAnswer = {
        "method": "sendMessage",
        "chat_id": chat_id,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if rows:
        answer["reply_markup"] = inline_keyboard(rows)
    return answer


def forwarded_card(
    chat_id: int,
    post: ForwardedPost,
    now: datetime,
    draft_id: UUID | None,
    button: ButtonFactory,
    *,
    preparation: ForwardPreparationState | None = None,
) -> TelegramAnswer:
    rows: ButtonRows = []
    if post.url:
        rows.append([{"text": "Открыть оригинал", "url": post.url}])
    expires_at = external_expires_at(MaterialKind.EXTERNAL, post.published_at)
    if draft_id is not None:
        text = "Комментарий уже в черновике. Откройте его, чтобы продолжить."
        rows.append([button("Открыть черновик", "draft", draft_id, 0)])
    elif post.url is None:
        text = "Перешлите сообщение из публичного канала со ссылкой на оригинал."
    elif expires_at is not None and now >= expires_at:
        text = "Срок актуальности материала истёк."
    else:
        text = {
            "queued": "Материал в очереди. Бот подготовит комментарий и проверит факты.",
            "preparing": "Бот готовит комментарий. Затем он проверит факты.",
            "ready": "Комментарий готов. Обновите карточку.",
            "blocked": "Источник запрещает автоматическую подготовку. Добавьте свой комментарий.",
            "unavailable": "Бот не смог прочитать оригинал. Добавьте свой комментарий.",
            "article_unavailable": "Статья недоступна. Откройте оригинал и добавьте комментарий.",
            "needs_editor": "Боту не хватило данных для комментария. Добавьте свой комментарий.",
            "failed": "Не удалось подготовить комментарий. Добавьте свой комментарий.",
        }.get(preparation or "", "Добавьте комментарий. Бот проверит факты после сохранения.")
        rows.insert(
            0,
            [
                button("Обновить", "forward", post.id, 0),
                button("Написать свой комментарий", "commentf", post.id, 0),
            ],
        )
    rows.append([button("К пересылкам", "forwards", None, 0)])
    return reply(chat_id, f"{post.source_name or 'Пересылка'}\n\n{text}", rows)


def home(principal: Principal, button: ButtonFactory) -> TelegramAnswer:
    rows = [
        [button(SECTIONS[name].title, SECTION_ACTIONS[name], None, 0)]
        for name in visible_sections(principal)
    ]
    return reply(
        _chat_id(principal),
        "Редакция\n\nВыберите раздел или перешлите материал в этот чат.",
        rows,
    )


def _chat_id(principal: Principal) -> int:
    if principal.telegram_user_id is None:
        raise AuthorizationError("Свяжите аккаунт редактора с Telegram.")
    return principal.telegram_user_id


def _short(value: str, length: int = 72) -> str:
    label = " ".join(value.split())
    return label if len(label) <= length else label[: length - 1].rstrip() + "…"


def _stamp(value: datetime | None, zone: ZoneInfo) -> str:
    return value.astimezone(zone).strftime("%d.%m %H:%M") if value else "Без даты"


def _navigation(
    button: ButtonFactory, operation: str, page: int, more: bool, target: UUID | None = None
) -> ButtonRows:
    steps = []
    if page > 0:
        steps.append(button("Предыдущая", operation, target, page - 1))
    if more:
        steps.append(button("Следующая", operation, target, page + 1))
    main = [button("В меню", "home", None, 0)]
    return [steps, main] if steps else [main]


async def drafts(
    session: AsyncSession,
    principal: Principal,
    *,
    page: int,
    button: ButtonFactory,
    search: str | None = None,
    for_release: bool = False,
    board: str | None = None,
    source_group: Literal["internal", "external", "own"] | None = None,
    approved: bool | None = None,
    heading: str = "",
) -> TelegramAnswer:
    items = await list_drafts(
        session,
        principal,
        limit=_PAGE_SIZE + 1,
        offset=page * _PAGE_SIZE,
        search=search,
        release_approved=approved
        if board
        else None
        if permits(principal, Action.MANAGE_PUBLICATIONS)
        else False,
        source_group=source_group,
        archived=board == "archive",
    )
    zone = ZoneInfo((await read_external_quota(session, principal)).timezone)
    rows: ButtonRows = []
    lines = []
    presence = {
        item.draft_id: item
        for item in await list_review_presence(
            session, principal, [draft.id for draft, _ in items[:_PAGE_SIZE]]
        )
    }
    operation = "release" if for_release else "draft"
    for draft, title in items[:_PAGE_SIZE]:
        label = _short(title or "Без заголовка")
        lines.append(f"{label}\n{MATERIAL_LABELS[draft.kind]} · {language_name(draft.language)}")
        if (review := presence.get(draft.id)) is not None:
            status = "Вы взяли в работу" if review.mine else f"В работе у {review.editor}"
            lines[-1] += f"\n🟠 {status}"
        if draft.editor_requested_at is not None:
            lines[-1] += "\nПередано редактору"
        if board != "archive":
            rows.append(
                [button(f"{label} · {_stamp(draft.created_at, zone)}", operation, draft.id, 0)]
            )
    if board:
        title, navigation = heading, board
        rows.append([button("К постам", "posts", None, 0)])
    elif for_release:
        title, navigation = "Согласование выпуска", "approvals"
    else:
        title, navigation = (
            (f"Поиск · {search}", "searchpage") if search else ("Черновики", "drafts")
        )
        rows.append([button("Найти черновик", "search", None, 0)])
        if permits(principal, Action.CREATE_CONTENT):
            rows[-1].append(button("Новый пост", "new", None, 0))
    return reply(
        _chat_id(principal),
        title + "\n\n" + ("\n\n".join(lines) or "На этой странице нет черновиков."),
        rows + _navigation(button, navigation, page, len(items) > _PAGE_SIZE),
    )


async def incoming(
    session: AsyncSession,
    principal: Principal,
    *,
    page: int,
    button: ButtonFactory,
    section: IncomingSection = "incoming",
) -> TelegramAnswer:
    authorize(principal, Action.PROCESS_INBOX)
    zone = ZoneInfo((await read_external_quota(session, principal)).timezone)
    limit, offset = _PAGE_SIZE + 1, page * _PAGE_SIZE
    cards: list[tuple[str, str, UUID]] = []
    if section == "forwards":
        posts = await list_forwarded_posts(session, principal, limit=limit, offset=offset)
        for post in posts:
            source_label = _short(post.source_name or "Пересланное сообщение", 48)
            name = f"{source_label} · {_stamp(post.published_at, zone)}"
            state = "Есть ссылка на оригинал" if post.url else "Нужна ссылка на оригинал"
            cards.append((name, state, post.id))
        title, action = "Пересылки", "forward"
    else:
        sources = await list_editorial_sources(
            session,
            limit=limit,
            offset=offset,
            view="manual" if section == "manual" else "editorial",
            kind=SourceKind.EXTERNAL,
        )
        for source in sources:
            name = f"{_short(source.source_name, 48)} · {_stamp(source.published_at, zone)}"
            reason = _short(source.selection_reason or "", 160)
            detail = " · ".join(
                filter(None, ("В работе" if source.candidate_status == "accepted" else "", reason))
            )
            cards.append((name, detail, source.id))
        title, action = ("Ручной разбор" if section == "manual" else "Рекомендации"), "candidate"
    lines = [f"{name}\n{detail}".rstrip() for name, detail, _ in cards[:_PAGE_SIZE]]
    rows = [[button(name, action, target, 0)] for name, _, target in cards[:_PAGE_SIZE]]
    rows.append(
        [
            button(label, operation, None, 0)
            for label, operation in (
                ("Рекомендации", "incoming"),
                ("Пересылки", "forwards"),
                ("Ручной разбор", "manual"),
            )
            if operation != section
        ]
    )
    return reply(
        _chat_id(principal),
        f"{title}\n\n" + ("\n\n".join(lines) or "На этой странице нет материалов."),
        rows + _navigation(button, section, page, len(cards) > _PAGE_SIZE),
    )


async def queues(
    session: AsyncSession,
    principal: Principal,
    *,
    page: int,
    button: ButtonFactory,
    section: QueueSection = "dev",
) -> TelegramAnswer:
    limit, offset = _PAGE_SIZE + 1, page * _PAGE_SIZE
    heading = "Очередь новостей разработки" if section == "dev" else "Очередь внешних материалов"
    if section == "dev":
        queue = await read_development_queue(session, principal, limit=limit, offset=offset)
        entries = queue.items
        if entries and not queue.history_ready:
            heading += "\nПервичный импорт ещё идёт."
        elif queue.blocked_by is not None:
            heading += "\nБолее ранняя новость задерживает очередь."
    else:
        external = await read_external_queue(session, principal, limit=limit, offset=offset)
        entries = external.items
    rows = []
    lines = []
    for entry in entries[:_PAGE_SIZE]:
        title = _short(entry.title or entry.source_name or "Материал")
        date = f"{entry.published_at:%d.%m.%Y} · " if entry.published_at is not None else ""
        lines.append(f"{title}\n{date}{_QUEUE_LABELS[entry.state]}")
        if entry.draft_id is not None:
            rows.append([button(title, "draft", entry.draft_id, 0)])
    rows.append(
        [
            button("Внешние материалы", "ext", None, 0)
            if section == "dev"
            else button("Новости разработки", "dev", None, 0),
            button("Медиаплан", "plan", None, 0),
        ]
    )
    return reply(
        _chat_id(principal),
        heading + "\n\n" + ("\n\n".join(lines) or "На этой странице нет материалов."),
        rows + _navigation(button, section, page, len(entries) > _PAGE_SIZE),
    )


def _plan_status(entry: PlanEntry) -> str:
    if entry.blocker is not None:
        return _PLAN_BLOCK_LABELS.get(entry.blocker, "Проверьте доступность выпуска")
    if entry.timing is not None:
        return _PLAN_STATUS[entry.timing]
    return "Время ещё не выбрано"


async def plan(
    session: AsyncSession,
    principal: Principal,
    *,
    page: int,
    platform_id: UUID | None = None,
    button: ButtonFactory,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter],
) -> TelegramAnswer:
    if platform_id is None:
        platforms = await plan_platforms(session, principal, automatic_adapter_keys)
        offset = page * _PAGE_SIZE
        rows = [
            [button(item.name, "plan", item.id, 0)]
            for item in platforms[offset : offset + _PAGE_SIZE]
        ]
        rows.append([button("Общие настройки выпуска", "mdmenu", None, 0)])
        return reply(
            _chat_id(principal),
            "Медиаплан · выберите площадку"
            if platforms
            else "Пока нет подключённых площадок с адаптером публикации.",
            rows + _navigation(button, "plan", page, len(platforms) > offset + _PAGE_SIZE),
        )
    media_plan = await read_media_plan(
        session,
        principal,
        platform_id=platform_id,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    entries = [
        (day.date.strftime("%d.%m"), entry) for day in media_plan.days for entry in day.entries
    ]
    entries.extend(("Без даты", entry) for entry in media_plan.unscheduled)
    start = page * _PAGE_SIZE
    batch = entries[start : start + _PAGE_SIZE]
    titles = await current_original_titles(
        session,
        {
            entry.draft_id
            for _, entry in batch
            if entry.blocker not in {"source_unavailable", "source_not_current"}
        },
    )
    zone = ZoneInfo(media_plan.timezone)
    first, last = media_plan.days[0].date, media_plan.days[-1].date
    heading = f"Медиаплан · {media_plan.platform.name}\n{first:%d.%m}–{last:%d.%m} · {zone.key}"
    if media_plan.paused:
        heading += "\nВыпуск на паузе."
    rows = []
    lines = []
    for date, entry in batch:
        kind = MATERIAL_LABELS[entry.kind]
        snapshot_title = None
        if entry.blocker not in {"source_unavailable", "source_not_current"}:
            snapshot_title = next(
                (target.title for target in entry.destinations if target.title), None
            )
        title = _short(snapshot_title or titles.get(entry.draft_id) or kind)
        instant = entry.scheduled_at or entry.started_at
        time = f" {instant.astimezone(zone):%H:%M}" if instant is not None else ""
        lines.append(f"{date}{time} · {_plan_status(entry)}\n{title} · {kind}")
        rows.append([button(f"{date}{time} · {title}", "draft", entry.draft_id, 0)])
    rows.append([button("Сменить площадку", "plan", None, 0)])
    return reply(
        _chat_id(principal),
        heading + "\n\n" + ("\n\n".join(lines) or "На этой странице нет выпусков."),
        rows + _navigation(button, "plan", page, len(entries) > start + _PAGE_SIZE, platform_id),
    )
