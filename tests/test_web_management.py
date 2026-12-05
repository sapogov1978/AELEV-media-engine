from datetime import timedelta

import pytest
from httpx import AsyncClient
from test_security_api import _AUTHOR_PASSWORD, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_api import client as client
from test_security_api import web_app as web_app

from aelev_media_engine import web
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.sessions import CSRF_COOKIE, SESSION_COOKIE, SESSION_LIFETIME

pytestmark = pytest.mark.postgres


async def test_panel_uses_browser_session_and_private_pages(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    anonymous = await client.get("/manage")
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/manage/login"
    entrance = await client.get("/manage/login")
    assert entrance.status_code == 200
    assert "Вход" in entrance.text and 'autocomplete="current-password"' in entrance.text
    assert "/manage/assets/manage.js" in entrance.text
    assert "'unsafe-inline'" not in entrance.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in entrance.headers["content-security-policy"]
    assert entrance.headers["cache-control"] == "no-store"

    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    page = await client.get("/manage")
    assert page.status_code == 200, page.text
    for section in (
        "users",
        "internal-sources",
        "external-sources",
        "platforms",
        "adapter-requests",
    ):
        assert f'href="/manage/{section}"' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert client.cookies[SESSION_COOKIE] not in page.text
    assert client.cookies[CSRF_COOKIE] not in page.text
    assert _OWNER_PASSWORD not in page.text

    expired = utc_now() + SESSION_LIFETIME + timedelta(seconds=1)
    monkeypatch.setattr(web, "utc_now", lambda: expired)
    session_expired = await client.get("/manage/users")
    assert session_expired.status_code == 303
    assert session_expired.headers["location"] == "/manage/login"


async def test_editor_panel_obeys_permissions_and_csrf_for_changes(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    created = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={"login": "editor", "password": _AUTHOR_PASSWORD, "roles": ["editor"]},
    )
    assert created.status_code == 201, created.text
    await login(client, "editor", _AUTHOR_PASSWORD)
    page = await client.get("/manage")
    assert page.status_code == 200
    assert 'href="/manage/users"' not in page.text
    assert "Адрес репозитория" in page.text
    assert (await client.get("/manage/users")).status_code == 403
    assert (await client.get("/api/v1/auth/actors")).status_code == 403
    assert (await client.get("/api/v1/sources/internal")).json() == []
    assert (await client.get("/api/v1/sources/external")).json() == []

    page = await client.get("/manage/platforms")
    assert page.status_code == 200 and "Добавить площадку" in page.text
    assert (await client.get("/manage/adapter-requests")).status_code == 200
    data = {
        "name": "Редакционная площадка",
        "destinations": [
            {"language": "ru", "url": "https://platform.example/ru"},
            {"language": "en", "enabled": False},
            {"language": "sr-Latn", "enabled": False},
        ],
    }
    rejected = await client.post("/api/v1/channels", json=data)
    assert rejected.status_code == 403
    assert (await client.get("/api/v1/channels")).json() == []
    added = await client.post("/api/v1/channels", headers=csrf(client), json=data)
    assert added.status_code == 201, added.text
    [request] = (await client.get("/api/v1/channels/adapter-requests")).json()
    assert request["platform_id"] == added.json()["id"]
    assert request["destinations"] == [{"language": "ru", "url": "https://platform.example/ru"}]

    assert (await client.post("/api/v1/auth/logout", headers=csrf(client))).status_code == 204
    assert (await client.get("/manage/platforms")).status_code == 303
