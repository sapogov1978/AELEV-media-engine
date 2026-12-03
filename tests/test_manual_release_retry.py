import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from test_editorial_api import _author
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import (
    _PAUSE,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _register,
)
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import ManualDeliveryAttempt
from aelev_media_engine.security.models import SecurityAudit

pytestmark = pytest.mark.postgres
_DISTRIBUTION = "/api/v1/distribution"


async def test_retry_requires_current_confirmed_absence_and_preserves_attempts(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    draft_id = await _new_draft(client, "Проверяем повтор ручной отправки.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    schedule = f"{_DISTRIBUTION}/{draft_id}/schedule"
    requested_schedule = {
        "approval_id": approved["id"],
        "scheduled_at": (utc_now() - timedelta(minutes=1)).isoformat(),
    }
    assert (
        await client.put(schedule, headers=csrf(client), json=requested_schedule)
    ).status_code == 200
    urls = {
        target["language"]: (
            f"{_DISTRIBUTION}/{draft_id}/destinations/{target['destination_id']}/manual"
        )
        for target in preview["targets"]
    }
    english = urls["en"]
    english_retry = f"{english}/retry"
    assert (await client.delete(urls["sr-Latn"], headers=csrf(client))).status_code == 204
    state = (await client.get(schedule)).json()
    cancelled_id = next(
        target["attempt_id"] for target in state["destinations"] if target["language"] == "sr-Latn"
    )
    assert (
        await client.post(
            f"{urls['sr-Latn']}/retry", headers=csrf(client), json={"attempt_id": cancelled_id}
        )
    ).status_code == 409

    first = await client.post(english, headers=csrf(client))
    assert first.status_code == 200, first.text
    first_id = first.json()["attempt_id"]
    first_retry = {"attempt_id": first_id}
    assert (
        await client.post(english_retry, headers=csrf(client), json=first_retry)
    ).status_code == 409

    record_absence = {**first_retry, "outcome": "not_published"}
    result = await client.put(english, headers=csrf(client), json=record_absence)
    assert result.status_code == 200 and result.json()["state"] == "absent"
    assert (
        await client.put(english, headers=csrf(client), json=record_absence)
    ).json() == result.json()
    assert (await client.post(english, headers=csrf(client))).status_code == 409
    assert (
        await client.post(f"{urls['ru']}/retry", headers=csrf(client), json=first_retry)
    ).status_code == 409
    author = await _author(client, "retry-author")
    assert (await client.post(english_retry, headers=author, json=first_retry)).status_code == 403
    await client.put(_PAUSE, headers=csrf(client), json={"paused": True})
    assert (
        await client.post(english_retry, headers=csrf(client), json=first_retry)
    ).status_code == 409
    await client.put(_PAUSE, headers=csrf(client), json={"paused": False})

    run_cli(migrated_schema, "alembic", "downgrade", "0025_control_routes")
    async with database_sessions() as session:
        old_rows = (
            await session.execute(
                text(
                    "SELECT state, started_at FROM publication_manual_attempts ORDER BY started_at"
                )
            )
        ).all()
    assert [row.state for row in old_rows] == ["cancelled", "cancelled"]
    assert old_rows[0].started_at is not None and old_rows[1].started_at is None
    async with database_sessions.begin() as session:
        await session.execute(
            text(
                """
                UPDATE publication_manual_attempts AS cancelled
                SET started_at = absent.started_at, started_by = absent.started_by
                FROM publication_manual_attempts AS absent
                WHERE cancelled.id = :cancelled_id AND absent.id = :first_id
                """
            ),
            {"cancelled_id": UUID(cancelled_id), "first_id": UUID(first_id)},
        )
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (
        await client.put(english, headers=csrf(client), json=record_absence)
    ).json() == result.json()
    assert (
        await client.post(
            f"{urls['sr-Latn']}/retry", headers=csrf(client), json={"attempt_id": cancelled_id}
        )
    ).status_code == 409

    restarted_app = create_app(migrated_schema)
    async with (
        restarted_app.router.lifespan_context(restarted_app),
        AsyncClient(
            transport=ASGITransport(app=restarted_app), base_url=str(client.base_url)
        ) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        responses = await asyncio.gather(
            *(
                restarted.post(english_retry, headers=csrf(restarted), json=first_retry)
                for _ in range(2)
            )
        )
    assert [response.status_code for response in responses] == [200, 200]
    second = responses[0].json()
    assert second == responses[1].json()
    assert second["attempt_id"] != first_id
    assert second["publication"] == first.json()["publication"]
    assert responses[0].headers["cache-control"] == "private, no-store"
    assert (await client.post(english, headers=csrf(client))).status_code == 409
    assert (
        await client.put(
            english,
            headers=csrf(client),
            json={"attempt_id": second["attempt_id"], "outcome": "not_published"},
        )
    ).status_code == 200
    assert (
        await client.post(english_retry, headers=csrf(client), json=first_retry)
    ).status_code == 409
    third_response = await client.post(
        english_retry, headers=csrf(client), json={"attempt_id": second["attempt_id"]}
    )
    assert third_response.status_code == 200, third_response.text
    third_id = third_response.json()["attempt_id"]
    published = {
        "attempt_id": third_id,
        "outcome": "published",
        "publication_url": "https://editorial.test/en/posts/finished",
    }
    assert (await client.put(english, headers=csrf(client), json=published)).json()[
        "state"
    ] == "published"
    assert (
        await client.post(english_retry, headers=csrf(client), json={"attempt_id": third_id})
    ).status_code == 409
    assert (
        await client.put(
            english, headers=csrf(client), json={"attempt_id": third_id, "outcome": "not_published"}
        )
    ).status_code == 409

    russian = await client.post(urls["ru"], headers=csrf(client))
    assert russian.status_code == 200, russian.text
    russian_id = russian.json()["attempt_id"]
    assert (
        await client.put(
            urls["ru"],
            headers=csrf(client),
            json={"attempt_id": russian_id, "outcome": "not_published"},
        )
    ).status_code == 200
    changed = _platform("Редакционная площадка", "editorial")
    changed["destinations"][1]["url"] = "https://editorial.test/ru/moved"
    changed["expected_version"] = platform["version"]
    assert (
        await client.put(f"/api/v1/channels/{platform['id']}", headers=csrf(client), json=changed)
    ).status_code == 200
    russian_retry = f"{urls['ru']}/retry"
    assert (
        await client.post(russian_retry, headers=csrf(client), json={"attempt_id": russian_id})
    ).status_code == 409
    new_preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    new_approval = await _confirm(client, draft_id, new_preview["preview_token"])
    assert (
        await client.put(
            schedule,
            headers=csrf(client),
            json={**requested_schedule, "approval_id": new_approval["id"]},
        )
    ).status_code == 200
    assert (
        await client.post(russian_retry, headers=csrf(client), json={"attempt_id": russian_id})
    ).status_code == 409

    state = (await client.get(schedule)).json()
    shipped = next(target for target in state["destinations"] if target["language"] == "en")
    assert shipped["attempt_id"] == third_id
    assert shipped["publication_url"] == published["publication_url"]
    async with database_sessions() as session:
        attempts = {
            str(attempt.id): attempt
            for attempt in await session.scalars(select(ManualDeliveryAttempt))
        }
        assert len(attempts) == 5
        assert attempts[first_id].state == attempts[second["attempt_id"]].state == "absent"
        assert attempts[second["attempt_id"]].retry_from_id == UUID(first_id)
        assert attempts[third_id].retry_from_id == UUID(second["attempt_id"])
        retried = await session.scalars(
            select(SecurityAudit.subject_id).where(
                SecurityAudit.action == "publication.manual_retried"
            )
        )
        assert {str(attempt_id) for attempt_id in retried} == {second["attempt_id"], third_id}
    with pytest.raises(AssertionError, match="Нельзя удалить сохранённые связи"):
        run_cli(migrated_schema, "alembic", "downgrade", "0025_control_routes")
