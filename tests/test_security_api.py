import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import run_cli
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    Resource,
    authorize,
    resolve_telegram_actor,
)
from aelev_media_engine.security.models import Actor, Role, SecurityAudit, WebSession
from aelev_media_engine.security.sessions import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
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
    assert response.json()["roles"] == ["administrator", "author", "editor"]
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


def test_role_permissions_require_resource_for_an_author() -> None:
    owner = uuid4()
    author = Principal(owner, "author", None, frozenset({Role.AUTHOR}))
    administrator = Principal(uuid4(), "admin", None, frozenset({Role.ADMINISTRATOR}))
    authorize(author, Action.EDIT_CONTENT, Resource(owner))
    authorize(administrator, Action.MANAGE_ACTORS)
    with pytest.raises(AuthorizationError):
        authorize(author, Action.EDIT_CONTENT)
    with pytest.raises(AuthorizationError):
        authorize(author, Action.EDIT_CONTENT, Resource(uuid4()))
    with pytest.raises(AuthorizationError):
        authorize(administrator, Action.APPROVE_PUBLICATION)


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
            assert by_telegram.roles == frozenset(Role)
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
        "roles": ["author"],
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
                _BASE + "/login", json={"login": "unknown", "password": invalid}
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
