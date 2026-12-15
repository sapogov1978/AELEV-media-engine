from __future__ import annotations

from typing import TYPE_CHECKING, Literal, cast
from zoneinfo import ZoneInfo

from aelev_media_engine.analytics.audience import audience_targets
from aelev_media_engine.editorial_bot.dialog_views import ButtonRows, drafts
from aelev_media_engine.editorial_bot.menu import SECTION_ACTIONS
from aelev_media_engine.navigation import SETTINGS_TABS
from aelev_media_engine.publication.expired import list_expired_posts
from aelev_media_engine.publication.feed import read_post_feed
from aelev_media_engine.publication.queue_overview import queue_overview
from aelev_media_engine.security.access import Action, authorize, permits
from aelev_media_engine.security.models import ROLE_LABELS

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer

POST_TABS = {
    "internal": "Посты из внутренних источников",
    "external": "Посты из внешних источников",
    "feed": "Лента",
    "expired": "Скисшие посты",
    "own": "Написать свой пост",
}
BOARDS: dict[str, tuple[Literal["internal", "external", "own"] | None, bool | None, str]] = {
    "intdrafts": ("internal", False, "Черновики"),
    "intposts": ("internal", True, "Согласованные посты"),
    "extdrafts": ("external", False, "Черновики"),
    "extposts": ("external", True, "Согласованные посты"),
    "owndrafts": ("own", False, "Черновики своих постов"),
    "archive": (None, None, "Архив несогласованных материалов"),
}


async def post_tab(dialog: _Dialog, name: str, page: int) -> TelegramAnswer:
    authorize(dialog.principal, Action.READ_CONTENT)
    rows: ButtonRows = []
    if name in BOARDS:
        group, approved, title = BOARDS[name]
        if group == "own":
            authorize(dialog.principal, Action.CREATE_CONTENT)
        return await drafts(
            dialog.session,
            dialog.principal,
            page=page,
            button=dialog.button,
            board=name,
            source_group=group,
            approved=approved,
            heading=title,
        )
    title = POST_TABS[name]
    if name in {"internal", "external"}:
        prefix = "int" if name == "internal" else "ext"
        rows.append(
            [
                dialog.button("Черновики", prefix + "drafts"),
                dialog.button("Согласованные посты", prefix + "posts"),
            ]
        )
        if name == "external":
            rows.append(
                [
                    dialog.button("Материалы из источников", "incoming"),
                    dialog.button("Пересылки", "forwards"),
                ]
            )
    elif name == "own":
        authorize(dialog.principal, Action.CREATE_CONTENT)
        rows.extend(
            [
                [dialog.button("Новый пост", "new")],
                [dialog.button("Черновики своих постов", "owndrafts")],
            ]
        )
    elif name == "feed":
        feed = await read_post_feed(
            dialog.session,
            dialog.principal,
            platform_id=None,
            from_date=None,
            to_date=None,
            search=None,
            limit=7,
            offset=page * 6,
        )
        items = feed.posts
        zone = ZoneInfo(feed.timezone)
        for post in items[:6]:
            label = post.title or post.text
            stamp = post.published_at.astimezone(zone).strftime("%d.%m %H:%M")
            title += f"\n\n{stamp} · {post.platform_name[:100]}\n{label[:180]}"
            if post.publication_url:
                rows.append(
                    [{"text": label[:56] or "Открыть публикацию", "url": post.publication_url}]
                )
        if not items:
            title += "\n\nПубликаций пока нет."
        rows.extend(dialog.form_rows("Площадка, даты и поиск", "posts?tab=feed"))
        _pager(dialog, rows, name, page, len(items) > 6)
    elif name == "expired":
        expired = await list_expired_posts(
            dialog.session, dialog.principal, limit=7, offset=page * 6
        )
        title += "\n\n" + (
            "\n".join((item.title or "Без заголовка")[:120] for item in expired[:6])
            or "Скисших постов пока нет."
        )
        rows.extend(dialog.form_rows("Открыть скисшие посты", "posts?tab=expired"))
        rows.append([dialog.button("Архив несогласованных материалов", "archive")])
        _pager(dialog, rows, name, page, len(expired) > 6)
    rows.append([dialog.button("К постам", "posts")])
    return dialog.message(title, *rows)


def _pager(dialog: _Dialog, rows: ButtonRows, name: str, page: int, more: bool) -> None:
    controls = []
    if page:
        controls.append(dialog.button("Назад", name, position=page - 1))
    if more:
        controls.append(dialog.button("Далее", name, position=page + 1))
    if controls:
        rows.append(controls)


async def open_section(dialog: _Dialog, name: str, page: int) -> TelegramAnswer:
    if name == "posts":
        rows = [
            [dialog.button(title, tab)]
            for tab, title in POST_TABS.items()
            if tab != "own" or permits(dialog.principal, Action.CREATE_CONTENT)
        ]
        rows.extend(dialog.form_rows("Открыть карточки постов", "posts"))
        return dialog.message("Посты", *rows)
    if name == "settings":
        rows = [
            [dialog.button(title, SECTION_ACTIONS[key.replace("-", "_")])]
            for key, (title, action) in SETTINGS_TABS.items()
            if permits(dialog.principal, action)
        ]
        return dialog.message("Настройки", *rows)
    if name == "cover":
        return dialog.message(
            "Обложка новостей разработки\n\nВ настройках загрузите JPEG до 1 МБ.",
            *dialog.form_rows("Открыть настройки обложки", "cover"),
        )
    if name == "overview":
        queue = await queue_overview(dialog.session)
        counts = cast(dict[str, int], queue["counts"])
        text = f"Обзор\n\nВ очереди: {sum(counts.values())}."
        if queue["paused"]:
            text += " Выпуск на паузе."
        audience = await dialog.audience.read(await audience_targets(dialog.session))
        subscribers = audience["subscribers"]
        text += f"\nПодписчики: {subscribers if subscribers is not None else 'нет данных'}."
        return dialog.message(text, *dialog.form_rows("По источникам и площадкам", "overview"))
    if name == "profile":
        roles = ", ".join(ROLE_LABELS[role] for role in sorted(dialog.principal.roles))
        return dialog.message(
            f"Личный кабинет\n\nЛогин: {dialog.principal.login}\nРоли: {roles}",
            *dialog.form_rows("Изменить профиль", "profile"),
        )
    return dialog.message(
        "Параметры системы", *dialog.form_rows("Настроить подключения", "installation")
    )
