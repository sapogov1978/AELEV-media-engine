import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND, fact_check_on_request
from aelev_media_engine.editorial.material_policy import (
    available_release_languages,
    release_languages,
)
from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    EditorialReview,
    FactCheckEvidence,
    FactCheckFinding,
    FactCheckReport,
    ReviewDecision,
    ReviewStage,
)
from aelev_media_engine.editorial.review_presentation import present_fact_check
from aelev_media_engine.editorial.service import (
    _SOURCE_URL,
    DraftConflict,
    DraftNotFound,
    _checked_text,
    check_external_freshness,
    current_revisions,
    get_draft,
    get_draft_for_change,
)
from aelev_media_engine.editorial.translation_jobs import enqueue_translations
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    OwnReleaseRequest,
    PublicationSchedule,
)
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
    stage: ReviewStage
    original_decision: EditorialReview | None
    decision: EditorialReview | None
    review_token: str
    source_approved: bool = False

    @property
    def include_fact_citations(self) -> bool:
        for decision in (self.decision, self.original_decision):
            if decision is not None and decision.decision is ReviewDecision.ACCEPTED:
                return decision.include_fact_citations
        return True

    @property
    def release_ready(self) -> bool:
        if not self.draft.author_approved:
            return self.decision is not None and self.decision.decision is ReviewDecision.ACCEPTED
        if self.stage is not ReviewStage.LOCALIZED or (
            self.decision is not None and self.decision.decision is ReviewDecision.REJECTED
        ):
            return False
        try:
            _check_decision(
                self, ReviewDecision.ACCEPTED, None, include_fact_citations=False, archive=False
            )
        except DraftConflict:
            return False
        return True

    def before_release_decision(self) -> "ReviewSnapshot":
        return replace(
            self,
            decision=None,
            review_token=_review_token(
                self.draft, self.stage, self.languages, self.original_decision, None
            ),
        )


def _normalize_findings(
    findings: list[FactCheckFinding], verdict: CheckVerdict
) -> list[FactCheckFinding]:
    error_message = "Некорректные данные проверки фактов"
    if not isinstance(findings, list) or len(findings) > _MAX_FINDINGS:
        raise DraftConflict(error_message)

    normalized: list[FactCheckFinding] = []
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) - {"citation_excerpt"} != _FINDING_FIELDS:
            raise DraftConflict(error_message)
        assertion = finding["assertion"]
        note = finding["note"]
        evidence = finding["evidence_urls"]
        excerpt = finding.get("citation_excerpt")
        if (
            not isinstance(assertion, str)
            or not isinstance(note, str)
            or not isinstance(evidence, list)
            or len(evidence) > _MAX_EVIDENCE_URLS
            or (excerpt is not None and not isinstance(excerpt, str))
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
        item = FactCheckFinding(
            assertion=_checked_text(assertion.strip(), _MAX_NOTE, error_message),
            verdict=finding_verdict,
            note=_checked_text(note, _MAX_NOTE, error_message) if note else "",
            evidence_urls=urls,
        )
        if excerpt and excerpt.strip() and finding_verdict is CheckVerdict.PASSED:
            item["citation_excerpt"] = _checked_text(excerpt, _MAX_NOTE, error_message)
        normalized.append(item)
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
    evidence: list[FactCheckEvidence] | None = None,
) -> FactCheckReport:
    """Записать результат доверенного проверяющего для точной языковой ревизии."""
    try:
        verdict = CheckVerdict(verdict)
    except ValueError:
        raise DraftConflict("Некорректная итоговая оценка проверки") from None
    normalized = _normalize_findings(findings, verdict)
    # Тот же замок сериализует изменение черновика и решение редактора.
    draft = await session.get(Draft, draft_id, with_for_update=True, populate_existing=True)
    if draft is None or draft.deleted_at is not None:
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
        evidence=[] if evidence is None else evidence,
        created_at=_next_created_at(previous),
    )
    session.add(report)
    await session.flush()
    return report


def _language_review(
    draft: Draft,
    revision: DraftRevision | None,
    original: DraftRevision | None,
    report: FactCheckReport | None,
    *,
    check_pending: bool = False,
) -> LanguageReview:
    if revision is None:
        return LanguageReview(None, LanguageReviewState.MISSING, None)
    if original is None or (
        revision.id != original.id and revision.original_revision_id != original.id
    ):
        return LanguageReview(revision, LanguageReviewState.STALE, None)
    if report is not None:
        verdict = present_fact_check(draft, report).verdict
        return LanguageReview(revision, LanguageReviewState(verdict.value), report)
    state = (
        LanguageReviewState.OPTIONAL
        if fact_check_on_request(draft) and not check_pending
        else LanguageReviewState.PENDING
    )
    return LanguageReview(revision, state, None)


def _pinned_ids(languages: Iterable[LanguageReview]) -> tuple[list[str], list[str]]:
    revision_ids: list[str] = []
    report_ids: list[str] = []
    for item in languages:
        if item.revision is not None:
            revision_ids.append(str(item.revision.id))
        if item.report is not None:
            report_ids.append(str(item.report.id))
    return revision_ids, report_ids


def _review_token(
    draft: Draft,
    stage: ReviewStage,
    languages: dict[Language, LanguageReview],
    original_decision: EditorialReview | None,
    decision: EditorialReview | None,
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
    decision_ids = [
        str(item.id) if item is not None else None for item in (original_decision, decision)
    ]
    identity: tuple[object, ...] = (str(draft.id), draft.version, stage.value, values, decision_ids)
    choices = tuple(
        item.include_fact_citations if item is not None else True
        for item in (original_decision, decision)
    )
    # Прежние согласования со ссылками сохраняют тот же токен.
    if not all(choices):
        identity += ({"include_fact_citations": choices},)
    payload = json.dumps(identity, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


async def _latest_decisions(
    session: AsyncSession, draft_id: UUID
) -> dict[ReviewStage, EditorialReview]:
    decisions = await session.scalars(
        select(EditorialReview)
        .where(EditorialReview.draft_id == draft_id)
        .distinct(EditorialReview.stage)
        .order_by(
            EditorialReview.stage, EditorialReview.created_at.desc(), EditorialReview.id.desc()
        )
    )
    return {decision.stage: decision for decision in decisions}


def _matches(
    decision: EditorialReview | None,
    languages: Iterable[LanguageReview],
    *,
    match_reports: bool = True,
) -> EditorialReview | None:
    revision_ids, report_ids = _pinned_ids(languages)
    if (
        decision is not None
        and decision.revision_ids == revision_ids
        and (not match_reports or decision.report_ids == report_ids)
    ):
        return decision
    return None


def approved_source_clause() -> ColumnElement[bool]:
    """Связать согласованную ревизию и черновик по обеим частям ключа решения."""
    from aelev_media_engine.editorial.selection_models import (
        EditorialCandidateDecision,
        EditorialSelection,
    )

    return (
        select(EditorialSelection.revision_id)
        .join(EditorialCandidateDecision)
        .where(
            EditorialSelection.draft_id == Draft.id,
            EditorialSelection.revision_id == Draft.source_revision_id,
            EditorialCandidateDecision.decision == "accepted",
        )
        .correlate(Draft)
        .exists()
    )


async def approved_source(session: AsyncSession, draft: Draft) -> bool:
    if draft.kind is not MaterialKind.EXTERNAL or draft.source_revision_id is None:
        return False
    return bool(
        await session.scalar(
            select(approved_source_clause()).select_from(Draft).where(Draft.id == draft.id)
        )
    )


def _review_snapshot(
    draft: Draft,
    languages: dict[Language, LanguageReview],
    latest: dict[ReviewStage, EditorialReview],
    *,
    source_approved: bool = False,
) -> ReviewSnapshot:
    original_decision = _matches(
        latest.get(ReviewStage.ORIGINAL),
        (languages[draft.language],),
        match_reports=not draft.author_approved,
    )
    decision = _matches(
        latest.get(ReviewStage.LOCALIZED), languages.values(), match_reports=not source_approved
    )
    if decision is not None and decision.draft_version != draft.version:
        decision = None
    if (
        original_decision is not None
        and not original_decision.confirmed_explicitly
        and (decision is None or decision.decision is not ReviewDecision.ACCEPTED)
    ):
        # Preserve the token for an existing final approval and its scheduled release.
        original_decision = None
        decision = None
    stage = ReviewStage.ORIGINAL
    if (
        source_approved
        or decision is not None
        or (original_decision is not None and original_decision.decision is ReviewDecision.ACCEPTED)
    ):
        stage = ReviewStage.LOCALIZED
    return ReviewSnapshot(
        draft,
        languages,
        stage,
        original_decision,
        decision,
        _review_token(draft, stage, languages, original_decision, decision),
        source_approved,
    )


async def _snapshot(
    session: AsyncSession,
    draft: Draft,
    latest: dict[ReviewStage, EditorialReview],
    *,
    pinned_reports: list[str] | None = None,
) -> ReviewSnapshot:
    revisions = await current_revisions(session, draft.id)
    reports_query = select(FactCheckReport)
    if pinned_reports is not None:
        reports_query = reports_query.where(
            FactCheckReport.id.in_(UUID(value) for value in pinned_reports)
        )
    records = await session.scalars(
        reports_query.where(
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
    own_check = None
    if draft.author_approved and original is not None and original.id not in reports:
        own_check = await session.scalar(
            select(Job.id)
            .where(
                Job.kind == FACT_CHECK_KIND,
                Job.payload["revision_id"].as_string() == str(original.id),
                Job.payload["schema_version"].as_integer() == 2,
                Job.state.in_((JobState.QUEUED, JobState.RUNNING)),
            )
            .limit(1)
        )
    languages: dict[Language, LanguageReview] = {}
    selected = set(release_languages(draft)) | {draft.language}
    for language in dict.fromkeys((*map(Language, draft.working_languages), draft.language)):
        if language not in selected:
            continue
        revision = by_language.get(language)
        report = reports.get(revision.id) if revision is not None else None
        languages[language] = _language_review(
            draft,
            revision,
            original,
            report,
            check_pending=language == draft.language and own_check is not None,
        )
    return _review_snapshot(
        draft, languages, latest, source_approved=await approved_source(session, draft)
    )


async def for_publication(session: AsyncSession, review: ReviewSnapshot) -> ReviewSnapshot:
    """Поздний отчёт виден редактору. В пост входят только согласованные ссылки."""
    final = review.decision
    if (
        not review.source_approved
        or final is None
        or final.decision != ReviewDecision.ACCEPTED
        or _pinned_ids(review.languages.values())[1] == final.report_ids
    ):
        return review
    return await _snapshot(
        session, review.draft, {ReviewStage.LOCALIZED: final}, pinned_reports=final.report_ids
    )


async def get_review(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, lock: bool = True
) -> ReviewSnapshot:
    draft = await get_draft(session, principal, draft_id, lock=lock)
    return await _snapshot(session, draft, await _latest_decisions(session, draft.id))


async def current_translation_approval(
    session: AsyncSession, draft: Draft, approval_id: UUID
) -> bool:
    """Проверить право задачи в транзакции, удерживающей замок черновика."""
    latest = await _latest_decisions(session, draft.id)
    if await approved_source(session, draft):
        final = latest.get(ReviewStage.LOCALIZED)
        if approval_id == draft.source_revision_id:
            return final is None or final.draft_version != draft.version
        if (
            not final
            or final.id != approval_id
            or final.decision is not ReviewDecision.ACCEPTED
            or not final.confirmed_explicitly
        ):
            return False
        return (await _snapshot(session, draft, latest)).decision is not None
    original = latest.get(ReviewStage.ORIGINAL)
    if (
        original is None
        or original.id != approval_id
        or original.decision is not ReviewDecision.ACCEPTED
        or not original.confirmed_explicitly
    ):
        return False
    snapshot = await _snapshot(session, draft, latest)
    return snapshot.original_decision is not None and (
        snapshot.decision is None or snapshot.decision.decision is not ReviewDecision.REJECTED
    )


def _check_decision(
    snapshot: ReviewSnapshot,
    decision: ReviewDecision,
    reason: str | None,
    *,
    include_fact_citations: bool,
    archive: bool,
) -> None:
    if decision is ReviewDecision.REJECTED:
        if reason is None and not archive:
            raise DraftConflict("Укажите причину отклонения")
        return

    if snapshot.draft.kind is MaterialKind.EXTERNAL and snapshot.draft.material_language is None:
        raise DraftConflict("Укажите язык внешнего материала перед согласованием")
    if not release_languages(snapshot.draft):
        raise DraftConflict("Для языка внешнего материала нет подходящего языка выпуска")
    original = snapshot.languages[snapshot.draft.language]
    if snapshot.stage is ReviewStage.ORIGINAL and original.revision is None:
        raise DraftConflict("Подготовьте исходный текст")
    states = (
        {original.state}
        if snapshot.stage is ReviewStage.ORIGINAL
        else {item.state for item in snapshot.languages.values()}
    )
    if states & {LanguageReviewState.MISSING, LanguageReviewState.STALE}:
        raise DraftConflict("Подготовьте актуальные тексты на языках выпуска")
    if (
        snapshot.stage is ReviewStage.LOCALIZED
        and original.revision is not None
        and original.revision.title is not None
        and any(
            item.revision is not None and item.revision.title is None
            for item in snapshot.languages.values()
        )
    ):
        raise DraftConflict("Подготовьте заголовки на языках выпуска")
    if snapshot.source_approved:
        return
    if states & {LanguageReviewState.PENDING, LanguageReviewState.FAILED}:
        raise DraftConflict("Устраните ошибки и дождитесь завершения проверки фактов")
    if (
        include_fact_citations
        and LanguageReviewState.WARNING in states
        and reason is None
        and not snapshot.draft.author_approved
    ):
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
    include_fact_citations: bool | None = None,
    archive: bool = False,
    ranked_external: bool = False,
) -> ReviewSnapshot:
    """Зафиксировать внутреннее решение редактора по показанным текстам и отчётам."""
    authorize(principal, Action.APPROVE_PUBLICATION)
    draft = await get_draft_for_change(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    if type(expected_version) is not int or draft.version != expected_version:
        raise DraftConflict("Черновик изменился. Повторно откройте редакторское ревью.")
    latest = await _latest_decisions(session, draft.id)
    snapshot = await _snapshot(session, draft, latest)
    if expected_review_token != snapshot.review_token:
        raise DraftConflict("Проверка материала изменилась. Повторно откройте редакторское ревью.")
    try:
        decision = ReviewDecision(decision)
    except ValueError:
        raise DraftConflict("Некорректное редакторское решение") from None
    if include_fact_citations is not None and type(include_fact_citations) is not bool:
        raise DraftConflict("Укажите, нужно ли добавить ссылки проверки в публикацию")
    reason = reason.strip() if reason is not None else None
    if reason:
        reason = _checked_text(reason, _MAX_NOTE, "Некорректное обоснование решения")
    else:
        reason = None
    now = utc_now()
    if archive:
        if decision is not ReviewDecision.REJECTED:
            raise DraftConflict("Архивировать можно только отклонённый пост")
        if await session.get(PublicationSchedule, draft.id) is not None:
            raise DraftConflict("Пост уже поставлен на выпуск")
        draft.archived_at = now
    if decision is ReviewDecision.ACCEPTED:
        plan = await session.get(ExternalPublicationPlan, draft.id)
        check_external_freshness(
            draft.kind, draft.published_at, now, requeued_at=plan.requeued_at if plan else None
        )
    else:
        draft.editor_requested_at = None
    citations = (
        snapshot.include_fact_citations
        if include_fact_citations is None
        else include_fact_citations
    )
    _check_decision(snapshot, decision, reason, include_fact_citations=citations, archive=archive)
    original = snapshot.languages[draft.language]
    revision_ids, report_ids = _pinned_ids(
        (original,) if snapshot.stage is ReviewStage.ORIGINAL else snapshot.languages.values()
    )
    stored = EditorialReview(
        id=uuid4(),
        draft_id=draft.id,
        draft_version=draft.version if snapshot.stage is ReviewStage.LOCALIZED else None,
        editor_id=principal.actor_id,
        stage=snapshot.stage,
        decision=decision,
        reason=reason,
        include_fact_citations=citations,
        confirmed_explicitly=True,
        revision_ids=revision_ids,
        report_ids=report_ids,
        created_at=_next_created_at(
            max((item.created_at for item in latest.values()), default=None)
        ),
    )
    session.add(stored)
    await session.flush()
    if (
        stored.stage is ReviewStage.ORIGINAL
        and decision is ReviewDecision.ACCEPTED
        and original.revision is not None
    ):
        current = [
            item.revision for item in snapshot.languages.values() if item.revision is not None
        ]
        if draft.kind is MaterialKind.EXTERNAL and ranked_external:
            from aelev_media_engine.publication.external_planning import queue_external

            await queue_external(session, draft, stored, now)
        elif draft.kind is not MaterialKind.OWN:
            await enqueue_translations(
                session, draft, original.revision, current, approval_id=stored.id, now=now
            )
    if snapshot.source_approved and ranked_external and decision is ReviewDecision.ACCEPTED:
        from aelev_media_engine.publication.external_planning import queue_external

        await queue_external(session, draft, stored, now)
    if decision is ReviewDecision.ACCEPTED:
        from aelev_media_engine.publication.variants import prepare_review_variants

        await prepare_review_variants(session, draft.id, stored.id)
    latest[stored.stage] = stored
    return _review_snapshot(
        draft, snapshot.languages, latest, source_approved=snapshot.source_approved
    )


async def set_release_languages(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    version: int,
    selected: tuple[Language, ...],
) -> Draft:
    draft = await get_draft_for_change(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    if draft.version != version:
        raise DraftConflict("Черновик изменился. Откройте актуальную карточку.")
    allowed = available_release_languages(draft)
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= set(allowed):
        raise DraftConflict("Выберите допустимые языки публикации без повторов.")
    ordered = tuple(language for language in allowed if language in selected)
    previous = release_languages(draft)
    if ordered == previous:
        return draft

    snapshot = (
        None if draft.kind is MaterialKind.OWN else await get_review(session, principal, draft_id)
    )
    draft.release_languages = (
        None if ordered == allowed else [language.value for language in ordered]
    )
    draft.version += 1
    await session.flush()
    if snapshot is None:
        await session.execute(
            delete(OwnReleaseRequest).where(
                OwnReleaseRequest.draft_id == draft_id, OwnReleaseRequest.approval_id.is_(None)
            )
        )
        return draft
    original = snapshot.languages[draft.language].revision
    if snapshot.source_approved and original is not None and draft.source_revision_id:
        await enqueue_translations(
            session,
            draft,
            original,
            await current_revisions(session, draft_id),
            approval_id=draft.source_revision_id,
            now=utc_now(),
            added_languages=set(ordered) - set(previous),
        )
        return draft
    approval = snapshot.original_decision
    if (
        original is not None
        and approval is not None
        and approval.decision is ReviewDecision.ACCEPTED
        and approval.confirmed_explicitly
    ):
        plan = await session.get(ExternalPublicationPlan, draft_id)
        if plan is not None and (plan.slot_until is None or plan.slot_until <= utc_now()):
            return draft
        await enqueue_translations(
            session,
            draft,
            original,
            await current_revisions(session, draft_id),
            approval_id=approval.id,
            now=utc_now(),
            added_languages=set(ordered) - set(previous),
            slot_key=as_utc(plan.slot_at).isoformat()
            if plan is not None and plan.slot_at
            else None,
        )
    return draft
