import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    EditorialReview,
    FactCheckFinding,
    FactCheckReport,
    ReviewDecision,
)
from aelev_media_engine.editorial.service import (
    _SOURCE_URL,
    DraftConflict,
    DraftNotFound,
    _authorized_draft,
    _checked_text,
    check_external_freshness,
    current_revisions,
    get_draft,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, Principal, authorize

_MAX_FINDINGS = 100
_MAX_EVIDENCE_URLS = 10
_MAX_NOTE = 2_000
_FINDING_FIELDS = {"assertion", "verdict", "note", "evidence_urls"}
_VERDICT_PRIORITY = {CheckVerdict.PASSED: 0, CheckVerdict.WARNING: 1, CheckVerdict.FAILED: 2}


class LanguageReviewState(StrEnum):
    MISSING = "missing"
    STALE = "stale"
    PENDING = "pending"
    OPTIONAL = "optional"
    PASSED = "passed"
    WARNING = "warning"
    FAILED = "failed"


@dataclass(frozen=True)
class LanguageReview:
    revision: DraftRevision | None
    state: LanguageReviewState
    report: FactCheckReport | None


@dataclass(frozen=True)
class ReviewSnapshot:
    draft: Draft
    languages: dict[Language, LanguageReview]
    decision: EditorialReview | None
    review_token: str


def _normalize_findings(
    findings: list[FactCheckFinding], verdict: CheckVerdict
) -> list[FactCheckFinding]:
    error_message = "Некорректные данные проверки фактов"
    if not isinstance(findings, list) or len(findings) > _MAX_FINDINGS:
        raise DraftConflict(error_message)

    normalized: list[FactCheckFinding] = []
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != _FINDING_FIELDS:
            raise DraftConflict(error_message)
        assertion = finding["assertion"]
        note = finding["note"]
        evidence = finding["evidence_urls"]
        if (
            not isinstance(assertion, str)
            or not isinstance(note, str)
            or not isinstance(evidence, list)
            or len(evidence) > _MAX_EVIDENCE_URLS
        ):
            raise DraftConflict(error_message)

        try:
            finding_verdict = CheckVerdict(finding["verdict"])
            urls = [
                _checked_text(_SOURCE_URL.validate_python(url, strict=True), 2_048, error_message)
                for url in evidence
            ]
        except ValueError:
            raise DraftConflict(error_message) from None
        if finding_verdict is CheckVerdict.PASSED and not urls:
            raise DraftConflict("Для подтверждённого утверждения нужна ссылка на доказательство")
        if _VERDICT_PRIORITY[finding_verdict] > _VERDICT_PRIORITY[verdict]:
            raise DraftConflict("Проверка содержит вывод строже итоговой оценки")

        note = note.strip()
        normalized.append(
            {
                "assertion": _checked_text(assertion.strip(), _MAX_NOTE, error_message),
                "verdict": finding_verdict,
                "note": _checked_text(note, _MAX_NOTE, error_message) if note else "",
                "evidence_urls": urls,
            }
        )
    return normalized


def _next_created_at(previous: datetime | None) -> datetime:
    now = utc_now()
    if previous is not None and now <= previous:
        return previous + timedelta(microseconds=1)
    return now


async def record_fact_check(
    session: AsyncSession,
    *,
    draft_id: UUID,
    revision_id: UUID,
    verdict: CheckVerdict,
    findings: list[FactCheckFinding],
) -> FactCheckReport:
    """Записать результат доверенного проверяющего для точной языковой ревизии."""
    try:
        verdict = CheckVerdict(verdict)
    except ValueError:
        raise DraftConflict("Некорректная итоговая оценка проверки") from None
    normalized = _normalize_findings(findings, verdict)
    # Тот же замок сериализует изменение черновика и решение редактора.
    draft = await session.get(Draft, draft_id, with_for_update=True, populate_existing=True)
    if draft is None:
        raise DraftNotFound("Черновик не найден")
    matching_revision = await session.scalar(
        select(DraftRevision.id).where(
            DraftRevision.draft_id == draft_id, DraftRevision.id == revision_id
        )
    )
    if matching_revision is None:
        raise DraftConflict("Ревизия не относится к этому черновику")
    previous = await session.scalar(
        select(FactCheckReport.created_at)
        .where(FactCheckReport.draft_id == draft_id, FactCheckReport.revision_id == revision_id)
        .order_by(FactCheckReport.created_at.desc(), FactCheckReport.id.desc())
        .limit(1)
    )
    report = FactCheckReport(
        id=uuid4(),
        draft_id=draft_id,
        revision_id=revision_id,
        verdict=verdict,
        findings=normalized,
        created_at=_next_created_at(previous),
    )
    session.add(report)
    await session.flush()
    return report


def _language_review(
    revision: DraftRevision | None,
    original: DraftRevision | None,
    report: FactCheckReport | None,
    *,
    optional: bool,
) -> LanguageReview:
    if revision is None:
        return LanguageReview(None, LanguageReviewState.MISSING, None)
    if original is None or (
        revision.id != original.id and revision.original_revision_id != original.id
    ):
        return LanguageReview(revision, LanguageReviewState.STALE, None)
    if report is not None:
        return LanguageReview(revision, LanguageReviewState(report.verdict.value), report)
    state = LanguageReviewState.OPTIONAL if optional else LanguageReviewState.PENDING
    return LanguageReview(revision, state, None)


def _pinned_ids(languages: dict[Language, LanguageReview]) -> tuple[list[str], list[str]]:
    revision_ids = [str(item.revision.id) for item in languages.values() if item.revision]
    report_ids = [str(item.report.id) for item in languages.values() if item.report]
    return revision_ids, report_ids


def _review_token(
    draft: Draft, languages: dict[Language, LanguageReview], decision: EditorialReview | None
) -> str:
    values = [
        (
            language.value,
            str(item.revision.id) if item.revision is not None else None,
            item.state.value,
            str(item.report.id) if item.report is not None else None,
        )
        for language, item in languages.items()
    ]
    decision_id = str(decision.id) if decision is not None else None
    payload = json.dumps((str(draft.id), draft.version, values, decision_id), separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


async def _latest_decision(session: AsyncSession, draft_id: UUID) -> EditorialReview | None:
    decisions = await session.scalars(
        select(EditorialReview)
        .where(EditorialReview.draft_id == draft_id)
        .order_by(EditorialReview.created_at.desc(), EditorialReview.id.desc())
        .limit(1)
    )
    return decisions.one_or_none()


async def _snapshot(
    session: AsyncSession, draft: Draft, latest: EditorialReview | None
) -> ReviewSnapshot:
    revisions = await current_revisions(session, draft.id)
    records = await session.scalars(
        select(FactCheckReport)
        .where(
            FactCheckReport.draft_id == draft.id,
            FactCheckReport.revision_id.in_(revision.id for revision in revisions),
        )
        .distinct(FactCheckReport.revision_id)
        .order_by(
            FactCheckReport.revision_id,
            FactCheckReport.created_at.desc(),
            FactCheckReport.id.desc(),
        )
    )
    reports = {report.revision_id: report for report in records}
    by_language = {revision.language: revision for revision in revisions}
    original = by_language.get(draft.language)
    languages: dict[Language, LanguageReview] = {}
    for language in Language:
        revision = by_language.get(language)
        report = reports.get(revision.id) if revision is not None else None
        languages[language] = _language_review(
            revision, original, report, optional=draft.kind is MaterialKind.DEVELOPMENT
        )
    revision_ids, report_ids = _pinned_ids(languages)
    decision = (
        latest
        if latest is not None
        and latest.draft_version == draft.version
        and latest.revision_ids == revision_ids
        and latest.report_ids == report_ids
        else None
    )
    return ReviewSnapshot(draft, languages, decision, _review_token(draft, languages, decision))


async def get_review(session: AsyncSession, principal: Principal, draft_id: UUID) -> ReviewSnapshot:
    draft = await get_draft(session, principal, draft_id)
    return await _snapshot(session, draft, await _latest_decision(session, draft.id))


def _check_decision(
    states: set[LanguageReviewState], decision: ReviewDecision, reason: str | None
) -> None:
    if decision is ReviewDecision.REJECTED:
        if reason is None:
            raise DraftConflict("Укажите причину отклонения")
        return

    if states & {LanguageReviewState.MISSING, LanguageReviewState.STALE}:
        raise DraftConflict("Подготовьте актуальные тексты на всех трёх языках")
    if states & {LanguageReviewState.PENDING, LanguageReviewState.FAILED}:
        raise DraftConflict("Устраните ошибки и дождитесь завершения проверки фактов")
    if LanguageReviewState.WARNING in states and reason is None:
        raise DraftConflict("Объясните решение по предупреждениям проверки фактов")


async def decide_review(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_version: int,
    expected_review_token: str,
    decision: ReviewDecision,
    reason: str | None = None,
) -> ReviewSnapshot:
    """Зафиксировать внутреннее решение редактора по показанным текстам и отчётам."""
    authorize(principal, Action.APPROVE_PUBLICATION)
    draft = await _authorized_draft(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    if type(expected_version) is not int or draft.version != expected_version:
        raise DraftConflict("Черновик изменился. Повторно откройте редакторское ревью.")
    latest = await _latest_decision(session, draft.id)
    snapshot = await _snapshot(session, draft, latest)
    if expected_review_token != snapshot.review_token:
        raise DraftConflict("Проверка материала изменилась. Повторно откройте редакторское ревью.")
    try:
        decision = ReviewDecision(decision)
    except ValueError:
        raise DraftConflict("Некорректное редакторское решение") from None
    reason = reason.strip() if reason is not None else None
    if reason:
        reason = _checked_text(reason, _MAX_NOTE, "Некорректное обоснование решения")
    else:
        reason = None
    if decision is ReviewDecision.ACCEPTED:
        check_external_freshness(draft.kind, draft.published_at, utc_now())
    _check_decision({item.state for item in snapshot.languages.values()}, decision, reason)
    revision_ids, report_ids = _pinned_ids(snapshot.languages)
    stored = EditorialReview(
        id=uuid4(),
        draft_id=draft.id,
        draft_version=draft.version,
        editor_id=principal.actor_id,
        decision=decision,
        reason=reason,
        revision_ids=revision_ids,
        report_ids=report_ids,
        created_at=_next_created_at(latest.created_at if latest is not None else None),
    )
    session.add(stored)
    await session.flush()
    return ReviewSnapshot(
        draft, snapshot.languages, stored, _review_token(draft, snapshot.languages, stored)
    )
