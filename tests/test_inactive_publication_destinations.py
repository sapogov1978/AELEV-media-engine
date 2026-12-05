from uuid import UUID

import pytest
from httpx import AsyncClient
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _qualify_fixture_routes,
)
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.registry import PublicationConflict


@pytest.mark.postgres
async def test_only_the_configured_language_can_enter_release(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    account = "https://t.me/aelev_review_fixture"
    channel = {
        "name": "Редакторская площадка Telegram",
        "destinations": [
            {"language": "ru", "url": account},
            {"language": "sr-Latn", "enabled": False, "url": None},
            {"language": "en", "enabled": False},
        ],
    }
    created = await client.post("/api/v1/channels", headers=csrf(client), json=channel)
    assert created.status_code == 201, created.text
    platform = created.json()
    await _qualify_fixture_routes(database_sessions, platform)
    lanes = {item["language"]: item for item in platform["destinations"]}
    assert lanes.keys() == {"ru", "sr-Latn", "en"}
    assert all(lanes[language]["url"] is None for language in ("sr-Latn", "en"))

    draft_id = await _new_draft(client, "Проверка публикации для одного аккаунта.")
    await _approve_texts(client, database_sessions, draft_id)
    preview_path = f"/api/v1/approvals/{draft_id}"
    available = (await client.get(preview_path)).json()["available_platform_names"]
    assert available == [platform["name"]]
    preview = await _choose(client, draft_id, 0, available)
    assert preview["blocker"] is None
    assert [(item["language"], item["url"]) for item in preview["targets"]] == [("ru", account)]
    approval = await _confirm(client, draft_id, preview["preview_token"])
    assert [item["destination_id"] for item in approval["targets"]] == [lanes["ru"]["id"]]

    async with database_sessions.begin() as session:
        with pytest.raises(PublicationConflict, match="выключено"):
            await propose_control_route(
                session,
                UUID(lanes["en"]["id"]),
                adapter_key="telegram",
                credential_ref="fixture",
                now=utc_now(),
            )
        route = await propose_control_route(
            session,
            UUID(lanes["ru"]["id"]),
            adapter_key="telegram",
            credential_ref="fixture",
            expected_destination_url=account,
            now=utc_now(),
        )
        assert route.destination_url == account

    removed = await client.put(
        f"/api/v1/channels/{platform['id']}",
        headers=csrf(client),
        json={
            "name": platform["name"],
            "expected_version": platform["version"],
            "destinations": [{"language": language, "enabled": False} for language in lanes],
        },
    )
    assert removed.status_code == 200, removed.text
    assert {item["id"] for item in removed.json()["destinations"]} == {
        item["id"] for item in lanes.values()
    }
    next_preview = (await client.get(preview_path)).json()
    assert next_preview["available_platform_names"] == []
    assert next_preview["blocker"] == "unavailable_platforms"
    assert next_preview["targets"] == []
    assert next_preview["approval"]["targets"] == approval["targets"]
    assert not next_preview["approval"]["current"]
    async with database_sessions.begin() as session:
        with pytest.raises(PublicationConflict, match="Адрес аккаунта изменился"):
            await propose_control_route(
                session,
                UUID(lanes["ru"]["id"]),
                adapter_key="telegram",
                credential_ref="fixture",
                expected_destination_url=account,
                now=utc_now(),
            )
