from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_publication_targets import Sessions, _approve_texts, _new_draft, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import set_selection
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.mastodon import (
    MASTODON_ADAPTER_KEY,
    MastodonAccount,
    MastodonPublisher,
)
from aelev_media_engine.publication.schemas import SelectionInput
from aelev_media_engine.security.credentials import CredentialVault


@pytest.mark.postgres
async def test_preview_selection_and_approval_share_the_adapter_capability(
    migrated_schema: Settings, database_sessions: Sessions
) -> None:
    account = MastodonAccount(
        uuid4(), "https://mastodon.example", "https://mastodon.example/@editor", "32"
    )
    adapter = MastodonPublisher(
        account, CredentialVault({"test": b"a" * 32}, "test"), database_sessions
    )
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        automatic_adapters={MASTODON_ADAPTER_KEY: adapter},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        data = _platform("Редакция", "editorial")
        for destination in data["destinations"]:
            if destination["language"] == "en":
                destination["url"] = account.account_url
        platform = await _register(client, data)
        routes: dict[str, str] = {}
        async with database_sessions.begin() as session:
            for destination in platform["destinations"]:
                route = await propose_control_route(
                    session,
                    UUID(destination["id"]),
                    adapter_key=MASTODON_ADAPTER_KEY,
                    credential_ref=str(account.credential_id),
                    now=utc_now(),
                )
                await session.flush()
                row = await session.get(ControlRoute, route.id)
                assert row is not None
                row.qualified_at = utc_now()
                if destination["language"] == "en":
                    routes[destination["id"]] = str(row.id)
        selection = {
            "expected_version": 0,
            "platform_names": [platform["name"]],
            "automatic_routes": routes,
        }
        own_id = await _new_draft(client, "Готовим анализ рынка.")
        external = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "title": "Глубина рынка",
                "text": "Результат интересен редакции.",
                "url": "https://papers.example.test/liquidity",
                "published_at": (utc_now() - timedelta(days=1)).isoformat(),
            },
        )
        assert external.status_code == 201, external.text
        for draft_id in (own_id, external.json()["id"]):
            await _approve_texts(client, database_sessions, draft_id)
            path = f"/api/v1/approvals/{draft_id}"
            response = await client.get(path)
            assert response.status_code == 200, response.text
            assert [
                option["route_id"] for option in response.json()["available_automatic_routes"]
            ] == list(routes.values())
            response = await client.put(
                f"{path}/destinations", headers=csrf(client), json=selection
            )
            assert response.status_code == 200, response.text
            response = await client.post(
                path,
                headers=csrf(client),
                json={"expected_preview_token": response.json()["preview_token"]},
            )
            assert response.status_code == 200, response.text

        image_draft_id = await _new_draft(client, "Подготовили график.")
        content_path = f"/api/v1/content/{image_draft_id}"
        current = await client.get(content_path)
        uploaded = await _upload(
            client, content_path, csrf(client), _png("blue"), current.json()["version"]
        )
        assert uploaded.status_code == 200, uploaded.text
        await _approve_texts(client, database_sessions, image_draft_id)
        path = f"/api/v1/approvals/{image_draft_id}"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["available_automatic_routes"] == []
        response = await client.put(f"{path}/destinations", headers=csrf(client), json=selection)
        assert response.status_code == 409, response.text

        # Persist a legacy key-only choice so final approval checks it independently.
        principal = await editor_principal(client, database_sessions)
        async with database_sessions.begin() as session:
            legacy_preview = await set_selection(
                session,
                principal,
                UUID(image_draft_id),
                SelectionInput.model_validate(selection),
                automatic_adapter_keys=frozenset({MASTODON_ADAPTER_KEY}),
            )
        assert legacy_preview.blocker is None
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["preview_token"] != legacy_preview.preview_token
        assert response.json()["blocker"] == "automatic_route_unavailable"
        response = await client.post(
            path,
            headers=csrf(client),
            json={"expected_preview_token": legacy_preview.preview_token},
        )
        assert response.status_code == 409, response.text
        response = await client.put(
            f"{path}/destinations",
            headers=csrf(client),
            json={**selection, "expected_version": 1, "automatic_routes": {}},
        )
        assert response.status_code == 200, response.text
        assert response.json()["blocker"] == "automatic_route_unavailable"
        assert response.json()["approval"] is None
        approved = await client.post(
            path,
            headers=csrf(client),
            json={"expected_preview_token": response.json()["preview_token"]},
        )
        assert approved.status_code == 200, approved.text
        assert all("route_id" not in target for target in approved.json()["targets"])
