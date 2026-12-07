from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review_models import CheckVerdict, FactCheckReport, ReviewStage
from aelev_media_engine.editorial.review_presentation import present_fact_check
from aelev_media_engine.editorial_bot.dialog_views import (
    LANGUAGE_PAGE_SIZE,
    ButtonRows,
    language_name,
    language_page,
)

if TYPE_CHECKING:
    from aelev_media_engine.editorial.review import ReviewSnapshot
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer

_FINDING_LABELS = {
    CheckVerdict.PASSED: "Подтверждено",
    CheckVerdict.WARNING: "Не подтверждено",
    CheckVerdict.FAILED: "Опровергнуто",
}
_REPORT_LABELS = {
    CheckVerdict.PASSED: "Проверка завершена",
    CheckVerdict.WARNING: "Есть замечания",
    CheckVerdict.FAILED: "Требуется правка",
}
_CLAIM_TEXT_LIMIT = 3600


@dataclass(frozen=True, slots=True)
class _ClaimPage:
    language: Language
    text: str
    evidence_urls: list[str]


def _reports(snapshot: ReviewSnapshot) -> list[tuple[Language, FactCheckReport]]:
    return [
        (language, item.report)
        for language, item in snapshot.languages.items()
        if item.report is not None
        and (snapshot.stage is ReviewStage.LOCALIZED or language == snapshot.draft.language)
    ]


def report_controls(dialog: _Dialog, snapshot: ReviewSnapshot) -> ButtonRows:
    if not _reports(snapshot):
        return []
    button = dialog.button(
        "Проверка фактов", "facts", snapshot.draft.id, version=snapshot.review_token
    )
    return [[button]]


def render_report(
    dialog: _Dialog, snapshot: ReviewSnapshot, position: int, *, language_list_page: int = 0
) -> TelegramAnswer:
    draft_id = snapshot.draft.id
    version = snapshot.review_token
    back = [dialog.button("К текстам", "reviews", draft_id)]
    summaries = []
    language_buttons: ButtonRows = []
    pages: list[_ClaimPage] = []
    for language, report in _reports(snapshot):
        report_view = present_fact_check(snapshot.draft, report)
        label = language_name(language)
        heading = f"{label} · {_REPORT_LABELS[report_view.verdict]}"
        if not report_view.findings:
            summaries.append(f"{heading}\nПроверка не дала выводов по конкретным утверждениям.")
            language_buttons.append([])
            continue
        counts = Counter(item["verdict"] for item in report_view.findings)
        summaries.append(
            "\n".join(
                (
                    heading,
                    *(
                        f"{outcome} · {counts[verdict]}"
                        for verdict, outcome in _FINDING_LABELS.items()
                    ),
                )
            )
        )
        language_buttons.append(
            [dialog.button(label, "facts", draft_id, len(pages) + 1, version=version)]
        )
        total = len(report_view.findings)
        for number, finding in enumerate(report_view.findings, 1):
            outcome = _FINDING_LABELS[finding["verdict"]]
            heading = f"Проверка фактов · {label}\nУтверждение {number} из {total} · {outcome}"
            assertion, note = finding["assertion"], finding["note"]
            text = f"{assertion}\n\n{note}" if note else assertion
            if note and len(text.encode("utf-16-le")) // 2 > _CLAIM_TEXT_LIMIT:
                pages.append(_ClaimPage(language, f"{heading}\n\n{assertion}", []))
                heading += "\nПояснение"
                text = note
            pages.append(_ClaimPage(language, f"{heading}\n\n{text}", finding["evidence_urls"]))

    if position == 0:
        start = language_list_page * LANGUAGE_PAGE_SIZE
        visible = summaries[start : start + LANGUAGE_PAGE_SIZE]
        rows = language_page(
            language_buttons,
            language_list_page,
            lambda label, page: dialog.button(label, "factslist", draft_id, page, version=version),
        )
        return dialog.message(
            "\n\n".join(("Проверка фактов", *visible)), *(row for row in rows if row), back
        )
    if not 1 <= position <= len(pages):
        return dialog.stale(draft_id)
    page = pages[position - 1]
    evidence: ButtonRows = []
    for number, url in enumerate(page.evidence_urls, 1):
        host = (urlsplit(url).hostname or "источник").removeprefix("www.")
        label = f"Источник {number}" if len(page.evidence_urls) > 1 else "Источник"
        evidence.append([{"text": f"{label} · {host}", "url": url}])
    navigation = []
    if position > 1 and pages[position - 2].language == page.language:
        navigation.append(dialog.button("Назад", "facts", draft_id, position - 1, version=version))
    if position < len(pages) and pages[position].language == page.language:
        navigation.append(dialog.button("Далее", "facts", draft_id, position + 1, version=version))
    if navigation:
        evidence.append(navigation)
    overview = [dialog.button("Итоги проверки", "facts", draft_id, version=version)]
    return dialog.message(page.text, *evidence, overview, back)
