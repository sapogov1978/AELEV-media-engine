from datetime import timedelta
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_translation import _process
from test_inbound import TICK_SECRET
from test_security_api import _BOOTSTRAP_TOKEN
from test_translation_source_policy import (
    _COMMENT,
    _admissions,
    _Provider,
    _set_permissions,
    _sourced_draft,
)

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("change", ["revocation", "expiry"])
async def test_signed_tick_stops_external_translation_after_admission_lapses(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    change: str,
) -> None:
    provider = _Provider()
    settings = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(
        settings,
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET), tick_max_jobs=1),
        translation_provider=provider,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        draft_url, source_id, editor = await _sourced_draft(
            client, database_sessions, observed_model=True, current_model=True
        )
        assert await _process(client) == 1
        assert len(provider.requests) == 1
        assert provider.requests[0].text == _COMMENT
        admissions = await _admissions(database_sessions)
        assert len(admissions) == 1

        if change == "revocation":
            await _set_permissions(database_sessions, source_id, editor, model=False)
        else:
            async with database_sessions.begin() as session:
                draft = await session.get(Draft, UUID(draft_url.rsplit("/", 1)[-1]))
                assert draft is not None
                draft.published_at = utc_now() - timedelta(days=14)

        assert await _process(client) == 1
        assert len(provider.requests) == 1
        assert await _admissions(database_sessions) == admissions
        response = await client.get(draft_url)
        assert response.status_code == 200, response.text
        assert {revision["language"] for revision in response.json()["revisions"]} == {
            "ru",
            provider.requests[0].target_language,
        }
