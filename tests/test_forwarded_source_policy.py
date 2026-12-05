from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from test_editorial_bot_ingress import (
    _EDITOR,
    _INBOX,
    _TELEGRAM,
    _WEBHOOK,
    _actor,
    _message,
    _origin,
)
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_fact_check import Checker
from test_editorial_translation import _accept_original
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, login
from test_translation_source_policy import _admissions, _permissions, _Provider, _set_permissions

from aelev_media_engine.editorial.fact_check import build_fact_check_handler
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.models import Language, MaterialLanguage
from aelev_media_engine.editorial.review_models import FactCheckReport
from aelev_media_engine.editorial.service import ExternalMaterial
from aelev_media_engine.editorial.translation import build_translation_handler
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.editorial_bot.intake import make_forwarded_draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import Role, SecurityAudit
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft, SourceKind, SourceUpdate
from aelev_media_engine.sources.service import register_source, set_source_enabled, update_source
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres


async def _create_forwarded_comment(
    client: AsyncClient, sessions: Sessions, *, allow_model: bool
) -> tuple[UUID, UUID, Principal]:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor = await _actor(client, "editor", "editor", _EDITOR)
    editor = Principal(actor, "editor", _EDITOR, frozenset({Role.EDITOR}))
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="telegram",
                url="https://t.me/markets",
                external_id="@markets",
                display_name="Рынки",
            ),
            principal=editor,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=_permissions(allow_model)),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        source_id = source.id

    response = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(301, forward_origin=_origin(utc_now()))
    )
    assert response.status_code == 200, response.text
    [forward] = (await client.get(_INBOX)).json()
    async with sessions.begin() as session:
        draft = await make_forwarded_draft(
            session,
            editor,
            UUID(forward["id"]),
            language=Language.RU,
            text="Автор пишет: «Исходная выборка покрывает один рынок».",
            material=ExternalMaterial(
                article_url="https://research.example.test/article", language=MaterialLanguage.EN
            ),
        )
        assert draft.source_revision_id is None
        return draft.id, source_id, editor


async def test_manual_forward_comment_never_reaches_checker_when_source_blocks_model(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    draft_id, _, _ = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=False
    )
    checker = Checker()
    result = await run_batch(
        database_sessions, {FACT_CHECK_KIND: build_fact_check_handler(checker)}
    )

    assert result.claimed == 1 and result.succeeded == 1
    assert checker.searches == [] and checker.checks == []
    async with database_sessions() as session:
        assert (
            await session.scalar(
                select(SecurityAudit.id).where(
                    SecurityAudit.action.in_(
                        ("fact_check.evidence_admitted", "fact_check.model_admitted")
                    )
                )
            )
            is None
        )
        assert (
            await session.scalar(
                select(FactCheckReport.id).where(FactCheckReport.draft_id == draft_id)
            )
            is None
        )


async def test_queued_forward_translations_stop_on_source_permission_revoke(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    draft_id, source_id, editor = await _create_forwarded_comment(
        editorial_bot_client, database_sessions, allow_model=True
    )
    draft_url = f"/api/v1/content/{draft_id}"
    await _accept_original(editorial_bot_client, database_sessions, draft_url)
    await _set_permissions(database_sessions, source_id, editor, model=False)

    provider = _Provider()
    result = await run_batch(
        database_sessions, {TRANSLATION_KIND: build_translation_handler(provider)}
    )

    assert result.claimed == 2 and result.succeeded == 2
    assert provider.requests == []
    assert await _admissions(database_sessions) == set()
    draft = (await editorial_bot_client.get(draft_url)).json()
    assert [revision["language"] for revision in draft["revisions"]] == ["ru"]
