from collections.abc import Mapping, Set
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.citations import publication_text_with_citations
from aelev_media_engine.editorial.fact_check import (
    ManualFactCheckStatus,
    request_manual_fact_check,
)
from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.review import (
    LanguageReviewState,
    ReviewSnapshot,
    decide_review,
    get_review,
)
from aelev_media_engine.editorial.review_models import (
    CheckVerdict,
    FactCheckReport,
    ReviewDecision,
    ReviewStage,
)
from aelev_media_engine.editorial.review_presentation import present_fact_check
from aelev_media_engine.editorial.service import DraftConflict, DraftNotFound
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import finalize_ranked_review
from aelev_media_engine.publication.automatic_schedule import dispatch_publication_now
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.access import AuthorizationError
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.worker import JobHandler

type ReviewToken = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$", max_length=64)]


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    expected_version: Annotated[
        int,
        Field(ge=1, description="Значение version из последнего ответа GET /{draft_id}/review."),
    ]
    expected_review_token: ReviewToken = Field(
        description="Значение review_token из того же ответа GET /{draft_id}/review."
    )
    decision: ReviewDecision
    reason: str | None = Field(
        default=None,
        description=(
            "Обязательно при отклонении и согласовании с предупреждением и публикацией ссылок."
        ),
    )
    include_fact_citations: StrictBool | None = Field(
        default=None,
        description=(
            "Добавить ссылки проверки фактов в текст поста. "
            "По умолчанию система добавляет ссылки. Без значения система сохраняет текущий выбор."
        ),
    )
    archive: StrictBool = Field(default=False, description="Переместить отклонённый пост в архив.")
    approve_single_language: StrictBool = Field(
        default=False, description="Завершить согласование текстов, если готов единственный текст."
    )


class FindingView(BaseModel):
    assertion: str
    verdict: CheckVerdict
    note: str
    evidence_urls: list[str]
    citation_excerpt: str | None = Field(
        default=None, description="Дословный фрагмент текста для размещения ссылки."
    )


class EvidenceView(BaseModel):
    url: str
    acquired_at: datetime
    sha256: str


class FactCheckPresentationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    verdict: CheckVerdict
    findings: list[FindingView]


class FactCheckReportView(FactCheckPresentationView):
    id: UUID
    evidence: list[EvidenceView]
    created_at: datetime
    presentation: FactCheckPresentationView = Field(description="Отчёт для редактора.")


class LanguageReviewView(BaseModel):
    revision_id: UUID | None
    title: str | None
    text: str | None
    text_with_fact_citations: str | None = Field(
        description="Текст со ссылками проверки фактов. Пустое значение, если тексты совпадают."
    )
    state: LanguageReviewState
    report: FactCheckReportView | None


class DecisionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    editor_id: UUID
    decision: ReviewDecision
    reason: str | None
    include_fact_citations: bool
    created_at: datetime


class EditorialReviewView(BaseModel):
    draft_id: UUID
    version: int
    review_token: ReviewToken
    source_approved: bool = Field(
        description="Редактор согласовал оригинал до подготовки внешнего поста."
    )
    original_language: Language
    include_fact_citations: bool
    stage: ReviewStage = Field(
        description="original — просмотр исходного текста, localized — просмотр всех языков."
    )
    languages: dict[Language, LanguageReviewView]
    original_decision: DecisionView | None = Field(
        description="Действующее решение по исходному тексту."
    )
    decision: DecisionView | None = Field(description="Действующее решение по текстам выпуска.")


def _report_view(draft: Draft, report: FactCheckReport) -> FactCheckReportView:
    return FactCheckReportView(
        id=report.id,
        verdict=report.verdict,
        findings=[FindingView.model_validate(finding) for finding in report.findings],
        evidence=[EvidenceView.model_validate(item) for item in report.evidence],
        created_at=report.created_at,
        presentation=FactCheckPresentationView.model_validate(present_fact_check(draft, report)),
    )


def _review_view(snapshot: ReviewSnapshot) -> EditorialReviewView:
    languages = {}
    origin_urls = tuple(
        url for url in (snapshot.draft.source_url, snapshot.draft.article_url) if url
    )
    for language, item in snapshot.languages.items():
        revision = item.revision if item.state is not LanguageReviewState.STALE else None
        text = revision.text if revision is not None else None
        cited = (
            publication_text_with_citations(text, item.report, origin_urls=origin_urls)
            if text is not None
            else None
        )
        languages[language] = LanguageReviewView(
            revision_id=revision.id if revision is not None else None,
            title=revision.title if revision is not None else None,
            text=text,
            text_with_fact_citations=cited if cited != text else None,
            state=item.state,
            report=(_report_view(snapshot.draft, item.report) if item.report is not None else None),
        )
    return EditorialReviewView(
        draft_id=snapshot.draft.id,
        version=snapshot.draft.version,
        review_token=snapshot.review_token,
        source_approved=snapshot.source_approved,
        original_language=snapshot.draft.language,
        include_fact_citations=snapshot.include_fact_citations,
        stage=snapshot.stage,
        languages=languages,
        original_decision=(
            DecisionView.model_validate(snapshot.original_decision)
            if snapshot.original_decision is not None
            else None
        ),
        decision=(
            DecisionView.model_validate(snapshot.decision)
            if snapshot.decision is not None
            else None
        ),
    )


def build_review_router(
    sessions: async_sessionmaker[AsyncSession],
    *,
    ranked_external: bool = False,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    job_handlers: Mapping[str, JobHandler] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/content", tags=["content"])

    @router.get(
        "/{draft_id:uuid}/review",
        summary="Открыть тексты и согласование публикации",
        description="Показывает текущий этап, языковые версии и результаты проверки фактов.",
    )
    async def show_review(
        request: Request, draft_id: UUID, bearer: BearerCredentials
    ) -> EditorialReviewView:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=False
                )
                snapshot = await get_review(session, principal, draft_id)
                return _review_view(snapshot)
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except DraftNotFound as error:
            raise HTTPException(404, str(error)) from None

    @router.post(
        "/{draft_id:uuid}/review",
        summary="Согласовать или отклонить тексты публикации",
        description=(
            "Для собственного поста команда согласует оригинал. "
            "Переводы запускает команда выпуска. "
            "Для новости разработки переводы запускает согласование оригинала. "
            "Для внешнего поста с настроенной оценкой переводы запускает назначение слота."
        ),
        openapi_extra=json_request_body(ReviewInput),
    )
    async def save_review(
        request: Request, draft_id: UUID, bearer: BearerCredentials, tasks: BackgroundTasks
    ) -> EditorialReviewView:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=True
                )
                data = await read_json_request(
                    request, ReviewInput, invalid_detail="Некорректный запрос к проверке материала"
                )
                snapshot = await decide_review(
                    session,
                    principal,
                    draft_id,
                    expected_version=data.expected_version,
                    expected_review_token=data.expected_review_token,
                    decision=data.decision,
                    reason=data.reason,
                    include_fact_citations=data.include_fact_citations,
                    archive=data.archive,
                    ranked_external=ranked_external,
                )
                if (
                    data.approve_single_language
                    and data.decision is ReviewDecision.ACCEPTED
                    and snapshot.stage is ReviewStage.LOCALIZED
                    and snapshot.decision is None
                    and len(snapshot.languages) == 1
                ):
                    snapshot = await decide_review(
                        session,
                        principal,
                        draft_id,
                        expected_version=snapshot.draft.version,
                        expected_review_token=snapshot.review_token,
                        decision=data.decision,
                        reason=data.reason,
                        include_fact_citations=data.include_fact_citations,
                    )
                finalized = await finalize_ranked_review(
                    session,
                    principal,
                    snapshot,
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
                handler = (job_handlers or {}).get(AUTOMATIC_DELIVERY_KIND)
                if finalized is not None and finalized[1] and handler is not None:
                    tasks.add_task(
                        dispatch_publication_now,
                        sessions,
                        finalized[0].id,
                        handler=handler,
                        adapter_keys=automatic_adapter_keys,
                    )
                return _review_view(snapshot)
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except (DraftConflict, PublicationConflict) as error:
            raise HTTPException(409, str(error)) from None
        except DraftNotFound as error:
            raise HTTPException(404, str(error)) from None

    @router.post(
        "/{draft_id:uuid}/fact-check",
        status_code=202,
        summary="Проверить факты новости разработки или собственного поста",
        description=(
            "Ставит проверку текущего оригинала в очередь. Отчёт доступен в карточке того же поста."
        ),
    )
    async def start_fact_check(
        request: Request, response: Response, draft_id: UUID, bearer: BearerCredentials
    ) -> dict[str, ManualFactCheckStatus]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=True
                )
                status = await request_manual_fact_check(session, principal, draft_id)
                response.headers["Location"] = f"/api/v1/content/{draft_id}/review"
                return {"status": status}
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except DraftConflict as error:
            raise HTTPException(409, str(error)) from None
        except DraftNotFound as error:
            raise HTTPException(404, str(error)) from None

    return router
