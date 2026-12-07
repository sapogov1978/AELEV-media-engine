import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import run_cli
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    resolve_telegram_actor,
)
from aelev_media_engine.security.models import Actor, Role, SecurityAudit, SessionKind, WebSession
from aelev_media_engine.security.sessions import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    hash_password,
    verify_password,
)

_BASE = "/api/v1/auth"
_BOOTSTRAP_TOKEN = "test-only-bootstrap-credential-credential"
_OWNER_PASSWORD = "only-a-test-password-for-owner"
_AUTHOR_PASSWORD = "only-a-test-password-for-author"
_TELEGRAM_USER = (1 << 53) + 303


@pytest.fixture
def web_app(migrated_schema: Settings) -> FastAPI:
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    return create_app(configured)


@pytest.fixture
async def client(web_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with (
        web_app.router.lifespan_context(web_app),
        AsyncClient(
            transport=ASGITransport(app=web_app), base_url="https://editor.test"
        ) as browser,
    ):
        yield browser


async def create_owner(client: AsyncClient) -> str:
    response = await client.post(
        _BASE + "/bootstrap",
        json={
            "bootstrap_token": _BOOTSTRAP_TOKEN,
            "login": "Owner",
            "password": _OWNER_PASSWORD,
            "telegram_user_id": _TELEGRAM_USER,
        },
    )
    assert response.status_code == 201
    assert response.json()["login"] == "owner"
    assert response.json()["roles"] == ["administrator"]
    assert _BOOTSTRAP_TOKEN not in response.text
    assert _OWNER_PASSWORD not in response.text
    return str(response.json()["actor_id"])


async def login(client: AsyncClient, account: str, password: str) -> None:
    response = await client.post(_BASE + "/login", json={"login": account, "password": password})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert password not in response.text
    assert client.cookies[SESSION_COOKIE] not in response.text
    assert client.cookies[CSRF_COOKIE] not in response.text
    cookies = response.headers.get_list("set-cookie")
    assert all("Secure" in value and "SameSite=strict" in value for value in cookies)
    assert any(value.startswith(SESSION_COOKIE) and "HttpOnly" in value for value in cookies)


def csrf(client: AsyncClient) -> dict[str, str]:
    return {CSRF_HEADER: client.cookies[CSRF_COOKIE]}


def test_role_permissions_inherit_editorial_work() -> None:
    operator = Principal(uuid4(), "operator", None, frozenset({Role.OPERATOR}))
    editor = Principal(uuid4(), "editor", None, frozenset({Role.EDITOR, Role.OPERATOR}))
    administrator = Principal(uuid4(), "admin", None, frozenset({Role.ADMINISTRATOR}))
    for actor in (operator, editor, administrator):
        authorize(actor, Action.PROCESS_INBOX)
        authorize(actor, Action.READ_CONTENT)
    for action in Action:
        authorize(administrator, action)
    for action in (Action.CREATE_CONTENT, Action.MANAGE_DESTINATIONS, Action.APPROVE_PUBLICATION):
        authorize(editor, action)
        with pytest.raises(AuthorizationError):
            authorize(operator, action)
    with pytest.raises(AuthorizationError):
        authorize(editor, Action.MANAGE_ACTORS)


async def test_invalid_password_hash_rejects_sign_in() -> None:
    assert not await verify_password(SecretStr(_OWNER_PASSWORD), "invalid")


@pytest.mark.postgres
async def test_bootstrap_is_once_under_concurrency(
    client: AsyncClient, migrated_schema: Settings
) -> None:
    responses = await asyncio.gather(
        *(
            client.post(
                _BASE + "/bootstrap",
                json={
                    "bootstrap_token": _BOOTSTRAP_TOKEN,
                    "login": name,
                    "password": _OWNER_PASSWORD,
                    "telegram_user_id": _TELEGRAM_USER + offset,
                },
            )
            for offset, name in enumerate(("First", "Second"))
        )
    )
    assert sorted(result.status_code for result in responses) == [201, 409]
    winner = next(result.json() for result in responses if result.status_code == 201)
    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine)() as session:
            assert await session.scalar(select(func.count()).select_from(Actor)) == 1
            by_telegram = await resolve_telegram_actor(session, winner["telegram_user_id"])
            assert by_telegram is not None
            assert str(by_telegram.actor_id) == winner["actor_id"]
            assert by_telegram.roles == frozenset({Role.ADMINISTRATOR})
            assert await resolve_telegram_actor(session, True) is None
            assert await resolve_telegram_actor(session, 1 << 63) is None
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_sessions_enforce_csrf_roles_and_revocation(
    client: AsyncClient, web_app: FastAPI, migrated_schema: Settings
) -> None:
    assert (await client.get(_BASE + "/session")).status_code == 401
    owner_id = await create_owner(client)
    await login(client, "OWNER", _OWNER_PASSWORD)
    assert (await client.get(_BASE + "/session")).json()["actor"]["actor_id"] == owner_id
    create = {
        "login": "Author",
        "password": _AUTHOR_PASSWORD,
        "roles": ["operator"],
        "telegram_user_id": _TELEGRAM_USER + 1,
    }
    assert (await client.post(_BASE + "/actors", json=create)).status_code == 403
    response = await client.post(_BASE + "/actors", json=create, headers=csrf(client))
    assert response.status_code == 201
    author_id = response.json()["actor_id"]
    assert _AUTHOR_PASSWORD not in response.text
    response = await client.post(
        _BASE + "/actors", json={**create, "login": "Alias"}, headers=csrf(client)
    )
    assert response.status_code == 409
    response = await client.patch(
        _BASE + "/actors/" + owner_id, json={"roles": ["editor"]}, headers=csrf(client)
    )
    assert response.status_code == 409
    response = await client.patch(
        _BASE + "/actors/" + owner_id, json={"enabled": False}, headers=csrf(client)
    )
    assert response.status_code == 409

    async with AsyncClient(
        transport=ASGITransport(app=web_app), base_url="https://editor.test"
    ) as author:
        await login(author, "author", _AUTHOR_PASSWORD)
        assert (await author.get(_BASE + "/actors")).status_code == 403
        assert (
            await author.post(_BASE + "/actors", json=create, headers=csrf(author))
        ).status_code == 403
        response = await client.patch(
            _BASE + "/actors/" + author_id, json={"enabled": False}, headers=csrf(client)
        )
        assert response.status_code == 200
        assert (await author.get(_BASE + "/session")).status_code == 401
        response = await client.patch(
            _BASE + "/actors/" + author_id, json={"enabled": True}, headers=csrf(client)
        )
        assert response.status_code == 200
        assert (await author.get(_BASE + "/session")).status_code == 401

    previous_token = client.cookies[SESSION_COOKIE]
    assert (await client.post(_BASE + "/logout")).status_code == 403
    headers = csrf(client)
    repeated = await asyncio.gather(
        client.post(_BASE + "/logout", headers=headers),
        client.post(_BASE + "/logout", headers=headers),
    )
    assert any(response.status_code == 204 for response in repeated)
    assert all(response.status_code in {204, 401} for response in repeated)
    assert (await client.get(_BASE + "/session")).status_code == 401
    client.cookies.set(SESSION_COOKIE, previous_token)
    assert (await client.get(_BASE + "/session")).status_code == 401

    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine)() as session:
            digest = hashlib.sha256(previous_token.encode()).digest()
            record = await session.get(WebSession, digest)
            assert record is not None and record.revoked_at is not None
            assert record.token_digest == digest
            audit = list(await session.scalars(select(SecurityAudit.action)))
            assert {"actor.created", "actor.updated", "session.created", "session.revoked"} <= set(
                audit
            )
            assert audit.count("session.revoked") == 1
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_expired_session_is_rejected(client: AsyncClient, migrated_schema: Settings) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine).begin() as session:
            digest = hashlib.sha256(client.cookies[SESSION_COOKIE].encode()).digest()
            record = await session.get(WebSession, digest)
            assert record is not None
            record.created_at -= timedelta(days=1)
            record.expires_at -= timedelta(days=1)
        assert (await client.get(_BASE + "/session")).status_code == 401
        assert (await client.post(_BASE + "/logout", headers=csrf(client))).status_code == 401
    finally:
        await engine.dispose()


@pytest.mark.postgres
@pytest.mark.usefixtures("unavailable_telegram_preview")
async def test_bearer_api_and_cookie_sessions_are_separate(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    browser_token = client.cookies[SESSION_COOKIE]
    token = await client.post(
        _BASE + "/token", json={"login": "owner", "password": _OWNER_PASSWORD}
    )
    assert token.status_code == 200
    assert token.headers["cache-control"] == "no-store"
    assert "set-cookie" not in token.headers
    assert token.json()["token_type"] == "Bearer" and token.json()["expires_in"] == 900
    bearer = token.json()["access_token"]
    headers = {"Authorization": f"Bearer {bearer}"}
    assert (await client.get("/api/v1/sources/external", headers=headers)).status_code == 200
    assert (await client.get(_BASE + "/actors", headers=headers)).status_code == 200
    response = await client.post(
        "/api/v1/sources/external",
        headers=headers,
        json={"url": "https://t.me/bearer_test_channel"},
    )
    assert response.status_code == 201

    response = await client.get(
        _BASE + "/session", headers={"Authorization": f"Bearer {browser_token}"}
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    duplicate = await client.get(_BASE + "/session", headers=list(headers.items()) * 2)
    assert duplicate.status_code == 401
    response = await client.get(
        _BASE + "/session", headers={"Cookie": f"{SESSION_COOKIE}={bearer}"}
    )
    assert response.status_code == 401
    revoked = await client.post(_BASE + "/logout", headers=headers)
    assert revoked.status_code == 204 and "set-cookie" not in revoked.headers
    assert (await client.get(_BASE + "/session", headers=headers)).status_code == 401
    assert (await client.get(_BASE + "/session")).status_code == 200


@pytest.mark.postgres
async def test_bearer_respects_roles_expiry_and_password_change(
    client: AsyncClient, migrated_schema: Settings
) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    actor = await client.post(
        _BASE + "/actors",
        headers=csrf(client),
        json={"login": "writer", "password": _AUTHOR_PASSWORD, "roles": ["operator"]},
    )
    assert actor.status_code == 201
    actor_path = _BASE + "/actors/" + actor.json()["actor_id"]
    credentials = {"login": "writer", "password": _AUTHOR_PASSWORD}
    issued = await client.post(_BASE + "/token", json=credentials)
    assert issued.status_code == 200
    bearer = issued.json()["access_token"]
    headers = {"Authorization": f"Bearer {bearer}"}
    assert (await client.get(_BASE + "/session", headers=headers)).json()["actor"][
        "login"
    ] == "writer"
    assert (await client.get(_BASE + "/actors", headers=headers)).status_code == 403
    assert (await client.get("/api/v1/sources/external", headers=headers)).status_code == 200

    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine).begin() as session:
            digest = hashlib.sha256(bearer.encode()).digest()
            record = await session.get(WebSession, digest)
            assert record is not None and record.kind == SessionKind.BEARER
            assert record.csrf_digest is None
            record.created_at -= timedelta(hours=1)
            record.expires_at -= timedelta(hours=1)
        assert (await client.get(_BASE + "/session", headers=headers)).status_code == 401
        issued = await client.post(_BASE + "/token", json=credentials)
        assert issued.status_code == 200
        headers = {"Authorization": "Bearer " + issued.json()["access_token"]}
        changed = await client.patch(
            actor_path, headers=csrf(client), json={"password": "only-test-replacement-password"}
        )
        assert changed.status_code == 200
        assert (await client.get(_BASE + "/session", headers=headers)).status_code == 401
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_login_limits_across_clients_and_hides_input(
    client: AsyncClient, web_app: FastAPI
) -> None:
    invalid = "test-only-unknown-field"
    response = await client.post(
        _BASE + "/login", json={"login": "unknown", "password": invalid, "extra": invalid}
    )
    assert response.status_code == 422
    assert invalid not in response.text
    response = await client.post(_BASE + "/login", data={"login": "unknown", "password": invalid})
    assert response.status_code == 415
    response = await client.post(
        _BASE + "/login",
        content=b"x" * (17 * 1024),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    for attempt in range(6):
        async with AsyncClient(
            transport=ASGITransport(app=web_app, client=(f"192.0.2.{attempt + 1}", 1000)),
            base_url="https://editor.test",
        ) as other_client:
            response = await other_client.post(
                _BASE + ("/login" if attempt % 2 == 0 else "/token"),
                json={"login": "unknown", "password": invalid},
            )
            assert response.status_code == (401 if attempt < 5 else 429)
            assert invalid not in response.text


@pytest.mark.postgres
def test_access_migration_preserves_queue(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0001")
    probe = ("aelev_media_engine", "enqueue-probe", "--key", "existing-queue")
    first = json.loads(run_cli(postgres_schema, *probe))
    run_cli(postgres_schema, "alembic", "upgrade", "head")
    assert json.loads(run_cli(postgres_schema, *probe)) == {"id": first["id"], "created": False}


@pytest.mark.postgres
async def test_bearer_migration_preserves_browser_sessions(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0005_source_polling")
    configured = postgres_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(configured)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as browser,
    ):
        actor_id = uuid4()
        previous = secrets.token_urlsafe(32)
        digest = hashlib.sha256(previous.encode()).digest()
        now = utc_now()
        engine = create_engine(postgres_schema)
        try:
            async with create_sessions(engine).begin() as session:
                await session.execute(
                    text("""
                        INSERT INTO actors (id, login, password_hash, enabled, created_at)
                        VALUES (:actor, 'owner', :password, true, :created_at)
                    """),
                    {
                        "actor": actor_id,
                        "password": await hash_password(SecretStr(_OWNER_PASSWORD)),
                        "created_at": now,
                    },
                )
                await session.execute(
                    text("""
                        INSERT INTO actor_roles (actor_id, role)
                        VALUES (:actor, 'administrator'), (:actor, 'author')
                    """),
                    {"actor": actor_id},
                )
                await session.execute(
                    text("""
                        INSERT INTO web_sessions
                            (token_digest, actor_id, csrf_digest, created_at, expires_at)
                        VALUES (:token, :actor, :csrf, :created_at, :expires_at)
                    """),
                    {
                        "token": digest,
                        "actor": actor_id,
                        "csrf": secrets.token_bytes(32),
                        "created_at": now,
                        "expires_at": now + timedelta(hours=1),
                    },
                )
            run_cli(postgres_schema, "alembic", "upgrade", "head")
            run_cli(postgres_schema, "alembic", "check")
            active = await browser.get(
                _BASE + "/session", headers={"Cookie": f"{SESSION_COOKIE}={previous}"}
            )
            assert active.status_code == 200 and active.json()["actor"]["actor_id"] == str(actor_id)
            assert active.json()["actor"]["roles"] == ["administrator", "operator"]
            issued = await browser.post(
                _BASE + "/token", json={"login": "owner", "password": _OWNER_PASSWORD}
            )
            assert issued.status_code == 200
            run_cli(postgres_schema, "alembic", "downgrade", "0005_source_polling")
            async with create_sessions(engine)() as session:
                tokens = await session.scalars(text("SELECT token_digest FROM web_sessions"))
                assert tokens.all() == [digest]
        finally:
            await engine.dispose()
