import asyncio
from uuid import uuid4

from conftest import run_cli
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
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
            session.add(
                ControlRoute(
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
