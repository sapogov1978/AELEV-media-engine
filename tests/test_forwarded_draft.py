import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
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
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.models import Draft, Language, MaterialLanguage
from aelev_media_engine.editorial.service import DraftConflict, ExternalMaterial
from aelev_media_engine.editorial_bot.intake import (
    ForwardedDraftExists,
    find_forwarded_draft,
    get_forwarded_post_for_comment,
    make_forwarded_draft,
)
from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import Role

pytestmark = pytest.mark.postgres


async def test_two_editors_keep_one_draft_for_a_forward(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editors = []
    for index in range(2):
        name = f"editor-{index}"
        user = _EDITOR + index
        actor = await _actor(client, name, "editor", user)
        editors.append(Principal(actor, name, user, frozenset({Role.EDITOR})))

    received = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(201, forward_origin=_origin(utc_now()))
    )
    assert received.status_code == 200, received.text
    [forward] = (await client.get(_INBOX)).json()
    post_id = UUID(forward["id"])
    material = ExternalMaterial(
        article_url="https://research.example.test/article", language=MaterialLanguage.EN
    )
    barrier = asyncio.Barrier(2)

    async def save(editor: Principal) -> Draft | ForwardedDraftExists:
        try:
            async with database_sessions.begin() as session:
                await barrier.wait()
                return await make_forwarded_draft(
                    session,
                    editor,
                    post_id,
                    language=Language.RU,
                    text=f"Комментарий редактора {editor.login}.",
                    material=material,
                    require_new=True,
                )
        except ForwardedDraftExists as existing:
            return existing

    async with asyncio.timeout(10):
        results = await asyncio.gather(*(save(editor) for editor in editors))
    [created] = [result for result in results if isinstance(result, Draft)]
    [collision] = [result for result in results if isinstance(result, ForwardedDraftExists)]
    assert collision.draft_id == created.id
    assert created.source_url == forward["url"]
    assert created.article_url == material.article_url

    async with database_sessions() as session:
        post = await session.get_one(ForwardedPost, post_id)
        drafts = (await session.scalars(select(Draft).where(Draft.request_id == post_id))).all()
        assert [draft.id for draft in drafts] == [created.id]
        for editor in editors:
            assert await find_forwarded_draft(session, editor, post) is drafts[0]

    removed = await client.delete(
        f"/api/v1/content/{created.id}", headers=csrf(client), params={"version": created.version}
    )
    assert removed.status_code == 204, removed.text
    for params in ({}, {"without_draft": "true"}):
        assert (await client.get(_INBOX, params=params)).json() == []
    async with database_sessions.begin() as session:
        with pytest.raises(DraftConflict, match="уже удалён"):
            await make_forwarded_draft(
                session,
                editors[0],
                post_id,
                language=Language.RU,
                text="Повторная попытка.",
                material=material,
                require_new=True,
            )


async def test_forward_comment_expires_from_original_publication_time(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor = await _actor(client, "editor", "editor", _EDITOR)
    editor = Principal(actor, "editor", _EDITOR, frozenset({Role.EDITOR}))
    published = utc_now().replace(microsecond=0) - timedelta(days=14)
    received = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(202, forward_origin=_origin(published))
    )
    assert received.status_code == 200, received.text
    [forward] = (await client.get(_INBOX)).json()

    async with database_sessions() as session:
        with pytest.raises(DraftConflict, match="Срок актуальности"):
            await get_forwarded_post_for_comment(
                session, editor, UUID(forward["id"]), now=published + timedelta(days=14)
            )


async def test_forward_can_save_with_append_only_intake_permissions(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor = await _actor(client, "editor", "editor", _EDITOR)
    editor = Principal(actor, "editor", _EDITOR, frozenset({Role.EDITOR}))
    received = await client.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(203, forward_origin=_origin(utc_now()))
    )
    assert received.status_code == 200, received.text
    [forward] = (await client.get(_INBOX)).json()

    async with database_sessions.begin() as session:
        role = f"test_forward_{uuid4().hex}"
        schema_name = await session.scalar(select(func.current_schema()))
        assert isinstance(schema_name, str) and session.bind is not None
        schema = session.bind.dialect.identifier_preparer.quote(schema_name)
        await session.execute(text(f"CREATE ROLE {role} NOLOGIN"))
        await session.execute(text(f"GRANT USAGE ON SCHEMA {schema} TO {role}"))
        await session.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}")
        )
        await session.execute(
            text(f"REVOKE UPDATE, DELETE ON {schema}.editorial_forwarded_posts FROM {role}")
        )
        await session.execute(text(f"SET LOCAL ROLE {role}"))
        assert (
            await session.scalar(
                select(func.has_table_privilege("editorial_forwarded_posts", "UPDATE"))
            )
            is False
        )
        draft = await make_forwarded_draft(
            session,
            editor,
            UUID(forward["id"]),
            language=Language.RU,
            text="Комментарий к пересланному материалу.",
            material=ExternalMaterial(
                article_url="https://research.example/test", language=MaterialLanguage.RU
            ),
            require_new=True,
        )
        assert draft.source_url == forward["url"]
        await session.rollback()
