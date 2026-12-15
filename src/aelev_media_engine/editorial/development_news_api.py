from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.development_news import (
    Decision,
    DevelopmentProposal,
    EditorialAction,
    queue_development_proposal,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    removed_revision,
)

_PATH = "/api/v1/content/development-proposals"


class ProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    source_revision_id: UUID = Field(description="Идентификатор записи ченджлога.")
    language: Language | None = Field(
        default=None, description="Язык новости. По умолчанию основной."
    )


class ProposalView(BaseModel):
    id: UUID
    source_revision_id: UUID
    source_url: str
    source_date: datetime
    language: Language
    automatic: bool
    status: Literal["queued", "running", "failed"] | Decision
    editor_action: EditorialAction | None
    editor_reason: str | None
    merge_draft_id: UUID | None
    draft_id: UUID | None
    url: str


def _view(proposal: DevelopmentProposal, job: Job) -> ProposalView:
    state: Literal["queued", "running", "failed"] | Decision
    if proposal.decision is not None:
        state = proposal.decision
    elif job.state == JobState.QUEUED:
        state = "queued"
    elif job.state == JobState.RUNNING:
        state = "running"
    else:
        state = "failed"
    return ProposalView(
        id=proposal.id,
        source_revision_id=proposal.source_revision_id,
        source_url=proposal.source_url,
        source_date=proposal.source_date,
        language=Language(proposal.language),
        automatic=proposal.automatic,
        status=state,
        editor_action=proposal.editor_action,
        editor_reason=proposal.editor_reason,
        merge_draft_id=proposal.merge_draft_id,
        draft_id=proposal.draft_id,
        url=f"{_PATH}/{proposal.id}",
    )


def build_development_news_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix=_PATH, tags=["content"])

    @asynccontextmanager
    async def editor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                authorize(principal, Action.PROCESS_INBOX)
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except SourceConflict as error:
            raise HTTPException(409, str(error)) from None
        except SourceNotFound as error:
            raise HTTPException(404, str(error)) from None

    @router.get("", summary="Посмотреть результаты отбора новостей разработки")
    async def proposals(
        request: Request,
        bearer: BearerCredentials,
        editor_action: EditorialAction | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ) -> list[ProposalView]:
        async with editor(request, bearer) as (session, _):
            rows = await session.execute(
                select(DevelopmentProposal, Job)
                .join(Job, Job.id == DevelopmentProposal.job_id)
                .join(SourceRevision, SourceRevision.id == DevelopmentProposal.source_revision_id)
                .where(~removed_revision())
                .where(
                    DevelopmentProposal.editor_action == editor_action if editor_action else true()
                )
                .order_by(DevelopmentProposal.source_date, DevelopmentProposal.id)
                .limit(limit)
                .offset(offset)
            )
            return [_view(proposal, job) for proposal, job in rows]

    @router.post(
        "",
        status_code=202,
        summary="Поставить датированную ревизию ченджлога на подготовку новости",
        openapi_extra=json_request_body(ProposalInput),
    )
    async def prepare_proposal(
        request: Request, bearer: BearerCredentials, response: Response
    ) -> ProposalView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, ProposalInput, invalid_detail="Укажите запись ченджлога для подготовки"
            )
            proposal = await queue_development_proposal(
                session, principal, data.source_revision_id, data.language
            )
            job = await session.get_one(Job, proposal.job_id)
            view = _view(proposal, job)
            response.headers["Location"] = view.url
            return view

    @router.get("/{proposal_id}", summary="Посмотреть результат по записи ченджлога")
    async def proposal(
        request: Request, bearer: BearerCredentials, proposal_id: UUID
    ) -> ProposalView:
        async with editor(request, bearer) as (session, _):
            item = await session.scalar(
                select(DevelopmentProposal)
                .join(SourceRevision, SourceRevision.id == DevelopmentProposal.source_revision_id)
                .where(DevelopmentProposal.id == proposal_id, ~removed_revision())
            )
            if item is None:
                raise HTTPException(404, "Запись подготовки новости не найдена")
            return _view(item, await session.get_one(Job, item.job_id))

    return router
