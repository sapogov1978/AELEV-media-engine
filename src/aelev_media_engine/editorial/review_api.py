from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review import (
    LanguageReviewState,
    ReviewSnapshot,
    decide_review,
    get_review,
)
from aelev_media_engine.editorial.review_models import CheckVerdict, ReviewDecision
from aelev_media_engine.editorial.service import DraftConflict, DraftNotFound
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import AuthorizationError
from aelev_media_engine.security.api import BearerCredentials, require_api_session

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
        default=None, description="Обязательно при отклонении и согласовании с предупреждением."
    )


class FindingView(BaseModel):
    assertion: str
    verdict: CheckVerdict
    note: str
    evidence_urls: list[str]


class FactCheckReportView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    verdict: CheckVerdict
    findings: list[FindingView]
    created_at: datetime


class LanguageReviewView(BaseModel):
    revision_id: UUID | None
    text: str | None
    state: LanguageReviewState
    report: FactCheckReportView | None


class DecisionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    editor_id: UUID
    decision: ReviewDecision
    reason: str | None
    created_at: datetime


class EditorialReviewView(BaseModel):
    draft_id: UUID
    version: int
    review_token: ReviewToken
    languages: dict[Language, LanguageReviewView]
    decision: DecisionView | None


def _review_view(snapshot: ReviewSnapshot) -> EditorialReviewView:
    return EditorialReviewView(
        draft_id=snapshot.draft.id,
        version=snapshot.draft.version,
        review_token=snapshot.review_token,
        languages={
            language: LanguageReviewView(
                revision_id=item.revision.id if item.revision is not None else None,
                text=item.revision.text if item.revision is not None else None,
                state=item.state,
                report=(
                    FactCheckReportView.model_validate(item.report)
                    if item.report is not None
                    else None
                ),
            )
            for language, item in snapshot.languages.items()
        },
        decision=(
            DecisionView.model_validate(snapshot.decision)
            if snapshot.decision is not None
            else None
        ),
    )


def build_review_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/content", tags=["content"])

    @router.get("/{draft_id:uuid}/review", summary="Открыть проверку материала")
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
        summary="Согласовать или отклонить тексты",
        description="Фиксирует решение редактора по версиям текстов и отчётам о проверке фактов.",
        openapi_extra=json_request_body(ReviewInput),
    )
    async def save_review(
        request: Request, draft_id: UUID, bearer: BearerCredentials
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
                )
                return _review_view(snapshot)
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except DraftConflict as error:
            raise HTTPException(409, str(error)) from None
        except DraftNotFound as error:
            raise HTTPException(404, str(error)) from None

    return router
