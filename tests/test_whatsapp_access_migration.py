import asyncio
from datetime import timedelta
from uuid import uuid4

from conftest import editor_principal, run_cli
from httpx import AsyncClient
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, login
from test_security_api import client as client
from test_security_api import web_app as web_app

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    get_control_attempt,
    propose_control_route,
    read_control_route,
    record_control_observation,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.models import Destination, Platform, PublicationAccountBinding
from aelev_media_engine.security.models import Credential


async def test_upgrade_retires_old_access_only(postgres_schema: Settings) -> None:
    await asyncio.to_thread(
        run_cli, postgres_schema, "alembic", "upgrade", "0069_development_channels"
    )
    engine = create_engine(postgres_schema)
    sessions = async_sessionmaker(engine)
    now = utc_now()
    shared, publish, separate, other = (uuid4() for _ in range(4))
    platform_id, destination_id, route_id = (uuid4() for _ in range(3))
    url = "https://whatsapp.com/channel/0029VbEFy5gIXnlrajvuE010"
    try:
        async with sessions.begin() as session:
            for identifier, provider, operation in (
                (shared, "whatsapp", "shared_account_setup"),
                (publish, "whatsapp", "publish"),
                (separate, "whatsapp", "destination_account_setup"),
                (other, "telegram", "publish"),
            ):
                session.add(
                    Credential(
                        id=identifier,
                        provider=provider,
                        account="test",
                        operation=operation,
                        key_version="test",
                        nonce=bytes(12),
                        ciphertext=bytes(32),
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.flush()
            await session.execute(
                text(
                    "INSERT INTO publication_platforms"
                    " (id, name, enabled, version, adapter_key, shared_credential_id,"
                    " shared_credential_fields)"
                    " VALUES (:id, 'Test', true, 2, 'whatsapp', :shared, ARRAY['token'])"
                ),
                {"id": platform_id, "shared": shared},
            )
            session.add(
                Destination(
                    id=destination_id,
                    platform_id=platform_id,
                    language=Language("en"),
                    url=url,
                    enabled=True,
                )
            )
            await session.flush()
            session.add(
                PublicationAccountBinding(
                    credential_id=publish,
                    destination_id=destination_id,
                    adapter_key="whatsapp",
                    destination_url=url,
                    version=1,
                    setup_credential_id=separate,
                    options={"newsletter_id": "123@newsletter", "destination_url": url},
                )
            )
            await session.execute(
                insert(ControlRoute).values(
                    id=route_id,
                    destination_id=destination_id,
                    version=1,
                    platform_version=2,
                    destination_url=url,
                    language=Language("en"),
                    adapter_key="whatsapp",
                    credential_ref=str(publish),
                    proposed_at=now,
                    qualified_at=now,
                )
            )
        await asyncio.to_thread(run_cli, postgres_schema, "alembic", "upgrade", "head")
        async with sessions() as session:
            platform = await session.get(Platform, platform_id)
            route = await session.get(ControlRoute, route_id)
            assert platform and route
            assert platform.adapter_key is None
            assert (platform.version, platform.destination_version) == (4, 3)
            assert platform.edit_version == platform.version and platform.credential_edits == 0
            assert platform.credential_generation == 2
            assert (
                platform.shared_credential_id is None and platform.shared_credential_fields is None
            )
            assert [(item.url, item.enabled) for item in platform.destinations] == [(url, True)]
            assert route.qualified_at == now and route.platform_version < platform.version
            for credential in await session.scalars(select(Credential)):
                if credential.id == other:
                    assert credential.ciphertext and credential.revoked_at is None
                else:
                    assert credential.revoked_at and credential.ciphertext is None
    finally:
        await engine.dispose()


async def test_upgrade_restores_only_uninterrupted_confirmed_whatsapp_routes(
    client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    now = utc_now()
    controls = {}
    for case in (
        "unchanged",
        "gap",
        "other_url",
        "other_access",
        "new_approval",
        "revoked",
        "no_new_channel",
    ):
        async with database_sessions.begin() as session:
            url = f"https://whatsapp.com/channel/{uuid4().hex}"
            destination = Destination(id=uuid4(), language=Language.RU, url=url, enabled=True)
            platform = Platform(
                id=uuid4(),
                name=case,
                version=2,
                enabled=True,
                credential_mode="separate",
                adapter_key="whatsapp",
                destinations=[destination],
            )
            credential = Credential(
                id=uuid4(),
                provider="whatsapp",
                account=case,
                operation="publish",
                key_version="test",
                nonce=bytes(12),
                ciphertext=bytes(32),
                created_at=now,
                updated_at=now,
            )
            session.add_all([platform, credential])
            await session.flush()
            session.add(
                PublicationAccountBinding(
                    credential_id=credential.id,
                    destination_id=destination.id,
                    adapter_key="whatsapp",
                    destination_url=url,
                    version=1,
                    options={},
                )
            )
            route = await propose_control_route(
                session,
                destination.id,
                adapter_key="whatsapp",
                credential_ref=str(credential.id),
                now=now,
            )
            approval = await approve_control_route(
                session,
                editor,
                route.id,
                ControlApprovalInput(
                    expected_route_token=route.route_token, scheduled_at=now, text="Проверка"
                ),
            )
            attempt = await reserve_control_attempt(session, approval.id, now=now)
            await record_control_observation(
                session,
                approval.id,
                ControlObservation(
                    attempt_id=attempt.request.attempt_id,
                    destination_url=url,
                    state="published",
                    provider_reference="test-post",
                ),
                now=now,
            )
            controls[case] = route, approval.id
            # Воспроизвести две смены версии по правилам до миграции 0075.
            platform.version = 4
            if case != "no_new_channel":
                added = Destination(id=uuid4(), language=Language.EN, url=f"{url}en", enabled=True)
                platform.destinations.append(added)
                await session.flush()
                await propose_control_route(
                    session,
                    added.id,
                    adapter_key="whatsapp",
                    credential_ref=str(uuid4()),
                    now=now + timedelta(seconds=3),
                )
            for version in (2, 3):
                if version == 2 and case == "gap":
                    continue
                newer = ControlRoute(
                    id=uuid4(),
                    destination_id=destination.id,
                    version=version,
                    platform_version=version + 1,
                    language=destination.language,
                    adapter_key="whatsapp",
                    proposed_at=now + timedelta(seconds=version),
                    destination_url=url + "x" if version == 2 and case == "other_url" else url,
                    credential_ref=str(
                        uuid4() if version == 2 and case == "other_access" else credential.id
                    ),
                )
                session.add(newer)
            if case == "new_approval":
                await session.flush()
                current = await read_control_route(session, editor, newer.id)
                await approve_control_route(
                    session,
                    editor,
                    current.id,
                    ControlApprovalInput(
                        expected_route_token=current.route_token, text="Новый пост"
                    ),
                )
            if case == "revoked":
                credential.revoked_at = now
                credential.ciphertext = credential.nonce = None

    previous = "0074_development_editor"
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "downgrade", previous)
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "upgrade", "head")
    async with database_sessions() as session:
        for case, (original, approval_id) in controls.items():
            result = await read_control_route(session, editor, original.id)
            restored = case == "unchanged"
            assert result.current is restored
            assert result.version == (4 if restored else 1)
            assert result.platform_version == (4 if restored else 2)
            assert result.route_token == original.route_token and result.qualified_at == now
            saved = await get_control_attempt(session, approval_id)
            assert saved is not None and saved.state == "published"

    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "downgrade", previous)
    async with database_sessions() as session:
        row = (
            await session.execute(
                text(
                    "SELECT version, platform_version FROM publication_control_routes WHERE id=:id"
                ),
                {"id": controls["unchanged"][0].id},
            )
        ).one()
        assert tuple(row) == (1, 2)
