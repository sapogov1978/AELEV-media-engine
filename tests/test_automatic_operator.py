from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import func, select
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _register,
)
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.service import _authorized_draft
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_operator import (
    cancel_bound_automatic_delivery,
    cancel_scheduled_automatic_destination,
    ensure_automatic_intent,
    list_automatic_deliveries,
    load_automatic_intent,
    reconcile_automatic_delivery,
)
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.access import Action, AuthorizationError
from aelev_media_engine.security.models import Role

pytestmark = pytest.mark.postgres


async def test_cancel_future_automatic_target_materializes_only_exact_intent_without_a_job(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(editorial_client, database_sessions)
    platform = await _register(editorial_client, _platform("Аккаунты", "editorial"))
    draft_id = await _new_draft(editorial_client, "Текст собственного поста.")
    other_id = await _new_draft(editorial_client, "Другой пост.")
    await _approve_texts(editorial_client, database_sessions, draft_id)
    preview = await _choose(editorial_client, draft_id, 0, [platform["name"]])
    approved = await _confirm(editorial_client, draft_id, preview["preview_token"])
    approved_id = UUID(approved["id"])
    scheduled_at = utc_now() + timedelta(hours=1)
    scheduled = await editorial_client.put(
        f"/api/v1/distribution/{draft_id}/schedule",
        json={"approval_id": approved["id"], "scheduled_at": scheduled_at.isoformat()},
        headers=csrf(editorial_client),
    )
    assert scheduled.status_code == 200, scheduled.text

    draft = UUID(draft_id)
    other = UUID(other_id)
    dest_by_lang = {item["language"]: UUID(item["id"]) for item in platform["destinations"]}
    dest = dest_by_lang["en"]
    async with database_sessions.begin() as session:
        route = await propose_control_route(
            session,
            dest,
            adapter_key="fixture",
            credential_ref="fixture:editorial-en",
            now=utc_now(),
        )
        # Договор входа оператора — сохранённое согласование точного автоматического назначения.
        saved = await session.get(PublicationApproval, approved_id)
        assert saved is not None
        automatic = Target.model_validate(
            {
                **next(item for item in saved.targets if UUID(str(item["destination_id"])) == dest),
                "mode": "automatic",
                "route_id": str(route.id),
                "route_version": route.version,
            }
        )
        saved.targets = [
            automatic.model_dump(mode="json") if UUID(str(item["destination_id"])) == dest else item
            for item in saved.targets
        ]
    author = replace(editor, roles=frozenset({Role.AUTHOR}))
    async with database_sessions.begin() as session:
        with pytest.raises(AuthorizationError):
            await list_automatic_deliveries(session, author, draft)
        assert await list_automatic_deliveries(session, editor, draft) == []
        with pytest.raises(PublicationConflict, match="автоматического маршрута"):
            await cancel_scheduled_automatic_destination(session, editor, draft, dest_by_lang["ru"])
        first = await cancel_scheduled_automatic_destination(session, editor, draft, dest)
        assert first.cancelled_at is not None
        assert first.job_state is None and first.attempt_id is None
        assert (
            first.draft_id == draft and first.destination_id == dest and first.route_id == route.id
        )
        assert first.approval_id == approved_id and first.scheduled_at == scheduled_at
        assert (
            await session.scalar(select(func.count()).where(Job.kind == AUTOMATIC_DELIVERY_KIND))
            == 0
        )

    async with database_sessions.begin() as session:
        await _authorized_draft(session, editor, draft, Action.MANAGE_PUBLICATIONS)
        schedule = await session.get(PublicationSchedule, draft)
        assert schedule is not None
        schedule.scheduled_at = scheduled_at + timedelta(hours=1)
        old_intent = await ensure_automatic_intent(session, schedule, automatic)
        assert old_intent.id == first.intent_id and old_intent.cancelled_at == first.cancelled_at
        again = await cancel_bound_automatic_delivery(session, editor, draft, first.intent_id)
        current = first.model_copy(update={"scheduled_at": schedule.scheduled_at})
        assert again == current
        assert await list_automatic_deliveries(session, editor, other) == []
        assert await list_automatic_deliveries(session, editor, draft) == [current]
        with pytest.raises(PublicationConflict, match="этого поста"):
            await load_automatic_intent(session, editor, other, first.intent_id)
        with pytest.raises(PublicationConflict, match="ожидающей сверки"):
            await reconcile_automatic_delivery(
                session, editor, draft, first.intent_id, adapter_keys=frozenset({"fixture"})
            )
