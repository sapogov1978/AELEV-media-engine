from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import JsonValue

from aelev_media_engine.analytics.api import (
    PublicationMissing,
    PublicationView,
    SnapshotView,
    read_publication,
    read_publications,
    read_snapshots,
)
from aelev_media_engine.analytics.contracts import Metric
from aelev_media_engine.analytics.reports import (
    AnalyticsReport,
    ReportDimension,
    ReportGroup,
    ReportPeriod,
    read_report,
)
from aelev_media_engine.editorial_bot.dialog_views import LANGUAGE_LABELS
from aelev_media_engine.editorial_bot.input_state import current_input
from aelev_media_engine.security.access import Action, authorize

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput

_PERIODS = {ReportPeriod.WEEK: "Неделя", ReportPeriod.MONTH: "Месяц"}
_DIMENSIONS = {
    ReportDimension.TOPIC: "По темам",
    ReportDimension.LANGUAGE: "По языкам",
    ReportDimension.PLATFORM: "По площадкам",
    ReportDimension.PUBLICATION: "По публикациям",
}
_METRICS = {
    Metric.VIEWS: "Просмотры",
    Metric.IMPRESSIONS: "Показы",
    Metric.REACH: "Охват",
    Metric.REACTIONS: "Реакции",
    Metric.COMMENTS: "Комментарии",
    Metric.SHARES: "Пересылки",
    Metric.CLICKS: "Переходы",
    Metric.AUDIENCE_CHANGE: "Изменение аудитории",
}
_REASONS = {
    "unsupported": "Интеграция не поддерживает показатель",
    "not_reported": "Площадка не предоставила значение",
    "access_denied": "Нет доступа к показателю",
    "temporarily_unavailable": "Показатель временно недоступен",
    "unverified_link": "Переходы не подтверждены",
    "not_collected": "Замеров пока нет",
}
_LANGUAGES = {language.value: label for language, label in LANGUAGE_LABELS.items()}
_LIMIT = 5


def _short(text: str) -> str:
    return " ".join(text.split())[:42]


def _title(item: PublicationView) -> str:
    return item.title or "Публикация без заголовка"


def _profile(report: AnalyticsReport, group: ReportGroup) -> str:
    label = group.label
    if report.group_by is ReportDimension.LANGUAGE:
        label = _LANGUAGES.get(label, label)
    if report.group_by is ReportDimension.PUBLICATION and label == group.key:
        label = "Публикация без заголовка"
    lines = [
        label,
        f"Публикаций {group.publications} · выпусков {group.deliveries}",
    ]
    for name, title in _METRICS.items():
        metric = group.metrics[name]
        lines.append(f"{title} · доступно для {metric.available} из {group.deliveries}")
        lines.extend(
            f"  {_count(item.value, item.basis)} · {item.source}, {item.basis},"
            f" версия {item.schema_version}"
            for item in metric.totals
        )
        lines.extend(
            f"  {_REASONS.get(reason, 'Нет данных')} · {count}"
            for reason, count in metric.reasons.items()
        )
    for label, rates in (("Доля переходов", group.ctr), ("Вовлечённость", group.engagement)):
        if not rates:
            lines.append(f"{label} · недоступно")
        lines.extend(
            f"{label} · {rate.ratio:.2%} ({rate.numerator} из {rate.denominator})"
            f" · {rate.source}, {rate.basis}, версия {rate.schema_version}"
            for rate in rates
        )
    return "\n".join(lines)


def _report_pages(report: AnalyticsReport) -> list[str]:
    pages: list[str] = []
    body = ""
    for group in report.groups:
        for paragraph in (*_profile(report, group).splitlines(), ""):
            if len(body) + len(paragraph) > 3000:
                pages.append(body.rstrip())
                body = ""
            body += paragraph + "\n"
    if body.strip():
        pages.append(body.rstrip())
    return pages or ["За этот период публикаций нет."]


async def open_section(dialog: _Dialog, page: int = 0) -> TelegramAnswer:
    await dialog.begin(
        "mu_report", period=ReportPeriod.WEEK.value, group=ReportDimension.TOPIC.value
    )
    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    assert state is not None
    return await _report(dialog, state, page)


def _report_button(
    dialog: _Dialog, state: EditorialBotInput, label: str, action: str, position: int = 0
) -> dict[str, JsonValue]:
    return dialog.button(label, action, state.id, position, version=str(state.id))


async def _report(dialog: _Dialog, state: EditorialBotInput, page: int = 0) -> TelegramAnswer:
    period = ReportPeriod(str(state.data["period"]))
    group = ReportDimension(str(state.data["group"]))
    on = state.data.get("on")
    report = await read_report(
        dialog.session,
        dialog.principal,
        period=period,
        group_by=group,
        on=date.fromisoformat(str(on)) if on else None,
        now=dialog.now,
    )
    pages = _report_pages(report)
    if not 0 <= page < len(pages):
        return await _report(dialog, state)
    until = report.until_date - timedelta(days=1)
    rows = [
        [
            _report_button(
                dialog, state, ("✓ " if value == period else "") + label, "murptperiod", index
            )
            for index, (value, label) in enumerate(_PERIODS.items())
        ],
        [
            _report_button(
                dialog, state, ("✓ " if value == group else "") + label, "murptgroup", index
            )
            for index, (value, label) in enumerate(tuple(_DIMENSIONS.items())[:2])
        ],
        [
            _report_button(
                dialog, state, ("✓ " if value == group else "") + label, "murptgroup", index
            )
            for index, (value, label) in enumerate(tuple(_DIMENSIONS.items())[2:], start=2)
        ],
        [
            _report_button(dialog, state, "Выбрать дату", "murptdate"),
            dialog.button("История публикаций", "murpthist"),
        ],
    ]
    navigation = []
    if page > 0:
        navigation.append(_report_button(dialog, state, "Назад", "murptpage", page - 1))
    if page + 1 < len(pages):
        navigation.append(_report_button(dialog, state, "Далее", "murptpage", page + 1))
    if navigation:
        rows.append(navigation)
    label = "Неделя" if period is ReportPeriod.WEEK else "Месяц"
    return dialog.message(
        f"Отчёт · {label} · {report.from_date:%d.%m.%Y} — {until:%d.%m.%Y}.\n"
        f"{_DIMENSIONS[group]} · {report.timezone}.\n\n{pages[page]}",
        *rows,
    )


async def _history(dialog: _Dialog, page: int) -> TelegramAnswer:
    await dialog.clear()
    items = await read_publications(
        dialog.session, dialog.principal, limit=_LIMIT + 1, offset=_LIMIT * page
    )
    rows = [
        [
            dialog.button(
                f"{_short(_title(item))} · {item.platform_name[:21]} · {item.language.value}"
                f" · {item.confirmed_at:%d.%m}",
                "murptpost",
                item.attempt_id,
            )
        ]
        for item in items[:_LIMIT]
    ]
    navigation = []
    if page:
        navigation.append(dialog.button("Назад", "murpthist", position=page - 1))
    if len(items) > _LIMIT:
        navigation.append(dialog.button("Далее", "murpthist", position=page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([dialog.button("К отчётам", "murptopen")])
    text = "История публикаций" if items else "Подтверждённых публикаций пока нет."
    return dialog.message(text, *rows)


async def _publication(dialog: _Dialog, target: UUID) -> TelegramAnswer:
    item = await read_publication(dialog.session, dialog.principal, target)
    zone = await dialog.zone()
    local = item.confirmed_at.astimezone(zone)
    description = [f"{_title(item)}", f"{item.platform_name} · {LANGUAGE_LABELS[item.language]}"]
    description.append(f"{local:%d.%m.%Y %H:%M} · {zone.key}")
    tags = [part for part in (item.topic, *item.tags) if part]
    if tags:
        description.append(" · ".join(tags))
    rows = [
        [dialog.button("Показать замеры", "murptsnap", target)],
        [dialog.button("К истории", "murpthist")],
    ]
    if item.source_url and item.source_url.startswith("https://"):
        rows.insert(0, [{"text": "Исходный материал", "url": item.source_url}])
    return dialog.message("\n".join(description), *rows)


def _count(value: int, basis: str | None) -> str:
    return f"≈{value}" if basis == "post_views_rounded" else str(value)


def _snapshot_text(item: SnapshotView, moment: datetime) -> str:
    lines = [f"Замер · {moment:%d.%m.%Y %H:%M}", f"{item.source} · версия {item.schema_version}"]
    for name, label in _METRICS.items():
        reading = item.metrics.get(name)
        value = (
            _count(reading.value, reading.basis)
            if reading is not None and reading.value is not None
            else _REASONS.get(
                reading.reason if reading is not None and reading.reason else "not_reported",
                "Недоступно",
            )
        )
        lines.append(f"{label} · {value}")
    return "\n".join(lines)


async def _snapshots(dialog: _Dialog, target: UUID, page: int) -> TelegramAnswer:
    items = await read_snapshots(dialog.session, dialog.principal, target, limit=3, offset=2 * page)
    zone = await dialog.zone()
    text = "\n\n".join(
        _snapshot_text(item, item.measured_at.astimezone(zone)) for item in items[:2]
    )
    rows = []
    navigation = []
    if page:
        navigation.append(dialog.button("Назад", "murptsnap", target, page - 1))
    if len(items) > 2:
        navigation.append(dialog.button("Далее", "murptsnap", target, page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([dialog.button("К публикации", "murptpost", target)])
    return dialog.message(text or "Для этой публикации ещё нет замеров.", *rows)


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.VIEW_REPORTS)
    operation = action.operation
    if operation in {"murptopen", "murpthist", "murptpost", "murptsnap"}:
        if not dialog.verifies(action, supplied):
            return dialog.stale()
        try:
            if operation == "murptopen":
                return await open_section(dialog)
            if operation == "murpthist":
                return await _history(dialog, action.position)
            if action.target is not None:
                if operation == "murptpost":
                    return await _publication(dialog, action.target)
                return await _snapshots(dialog, action.target, action.position)
        except PublicationMissing as error:
            return dialog.message(str(error), [dialog.button("К истории", "murpthist")])
        return dialog.stale()
    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    if (
        state is None
        or state.action != "mu_report"
        or action.target != state.id
        or not dialog.verifies(action, supplied, str(state.id))
    ):
        return dialog.stale()
    if operation == "murptpage":
        return await _report(dialog, state, action.position)
    if operation == "murptdate":
        await dialog.begin("mu_report_date", **state.data)
        return dialog.message(
            "Введите дату внутри периода отчёта в формате ДД.ММ.ГГГГ.",
            [dialog.button("К отчётам", "murptopen")],
        )
    if operation == "murptperiod" and action.position < len(_PERIODS):
        return await _set_report(dialog, state, period=tuple(_PERIODS)[action.position].value)
    if operation == "murptgroup" and action.position < len(_DIMENSIONS):
        return await _set_report(dialog, state, group=tuple(_DIMENSIONS)[action.position].value)
    return dialog.stale()


async def _set_report(
    dialog: _Dialog, previous: EditorialBotInput, **change: JsonValue
) -> TelegramAnswer:
    await dialog.begin("mu_report", **(previous.data | change))
    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    assert state is not None
    return await _report(dialog, state)


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    authorize(dialog.principal, Action.VIEW_REPORTS)
    if state.action == "mu_report_date":
        try:
            entered = datetime.strptime(text or "", "%d.%m.%Y").date()
            # Расчёт календарной границы требует несколько дней после выбранной даты.
            if not date(2, 1, 1) <= entered <= date(9998, 12, 31):
                raise ValueError
        except ValueError:
            return dialog.message(
                "Введите дату в формате ДД.ММ.ГГГГ.",
                [dialog.button("К отчётам", "murptopen")],
            )
        return await _set_report(dialog, state, on=entered.isoformat())
    return await _report(dialog, state)
