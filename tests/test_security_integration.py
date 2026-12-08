import hashlib
import hmac
import json
from time import time
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings

TICK_SECRET = "local-test-only-tick-key-32-bytes-long"


def tick_headers(tick_id: UUID, timestamp: int) -> dict[str, str]:
    body_hash = hashlib.sha256(b"").hexdigest()
    message = f"v1\n{timestamp}\n{tick_id}\n{body_hash}".encode()
    signature = hmac.digest(TICK_SECRET.encode(), message, "sha256").hex()
    return {
        "X-AELEV-Tick-ID": str(tick_id),
        "X-AELEV-Tick-Timestamp": str(timestamp),
        "X-AELEV-Tick-Signature": f"sha256={signature}",
    }


@pytest.mark.postgres
async def test_upgrade_from_foundation_keeps_queued_work(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0001")
    command = ("aelev_media_engine", "enqueue-probe", "--key", "before-security")
    original = json.loads(run_cli(postgres_schema, *command))
    app = create_app(postgres_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client,
    ):
        assert (await client.get("/readyz")).status_code == 503
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        run_cli(postgres_schema, "alembic", "check")
        assert (await client.get("/readyz")).status_code == 200

    assert json.loads(run_cli(postgres_schema, *command)) == {
        "id": original["id"],
        "created": False,
    }


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_signed_scheduler_tick_processes_work_once(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_TICK_SECRET", TICK_SECRET)
    run_cli(migrated_schema, "aelev_media_engine", "enqueue-probe", "--key", "first-tick")
    app = create_app(migrated_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client,
    ):
        assert (await client.post("/internal/tick")).status_code == 401
        expired = tick_headers(uuid4(), int(time()) - 400)
        assert (await client.post("/internal/tick", headers=expired)).status_code == 401

        headers = tick_headers(uuid4(), int(time()))
        first = await client.post("/internal/tick", headers=headers)
        assert first.status_code == 200
        assert first.json()["status"] == "processed"
        assert first.json()["claimed"] == first.json()["succeeded"] == 1

        run_cli(migrated_schema, "aelev_media_engine", "enqueue-probe", "--key", "second-tick")
        replay = await client.post("/internal/tick", headers=headers)
        assert replay.status_code == 200
        assert replay.json()["status"] == "duplicate"

        second = await client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
        assert second.status_code == 200
        assert second.json()["claimed"] == second.json()["succeeded"] == 1
