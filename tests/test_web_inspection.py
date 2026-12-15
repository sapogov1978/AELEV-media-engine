from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login
from test_sources import _confirm, _register
from test_web_own_release import _editor_page, pw

from aelev_media_engine.ai.budget import AiUsage
from aelev_media_engine.job_models import AttemptState, Job, JobAttempt, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND
from aelev_media_engine.sources.schemas import SourceOperation

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]


async def _owner(client: AsyncClient) -> str:
    owner = await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    return owner


async def test_sources_grant_is_explicit_versioned_and_not_retroactive(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await _owner(client)
    source = await _register(client, database_sessions, "reports")
    await _confirm(
        client, database_sessions, source.id, SourceOperation.STORE, SourceOperation.VIEW
    )
    base = f"/api/v1/sources/external/{source.id}"
    before = (await client.get(base + "/diagnostics")).json()
    assert "model" not in before["permissions"]
    body = {
        "expected_version": before["version"],
        "store": True,
        "model": True,
        "view": True,
        "poll_interval_seconds": 360,
    }
    assert (await client.put(base + "/permissions", json=body)).status_code == 403
    assert (
        await client.put(base + "/permissions", headers=csrf(client), json={**body, "store": False})
    ).status_code == 422
    async with _editor_page(client) as page:
        await page.goto(str(client.base_url.join("/manage/external-sources")))
        await page.locator("summary.source-summary").first.click()
        await page.get_by_role("button", name="Разрешения и диагностика").click()
        model = page.get_by_label("Передавать текст модели")
        await pw.expect(model).not_to_be_checked()
        await model.check()
        await page.get_by_label("Интервал опроса в секундах").fill("360")
        save = page.get_by_role("button", name="Сохранить разрешения")
        page.once("dialog", lambda dialog: dialog.dismiss())
        await save.click()
        await pw.expect(save).to_be_enabled()
        assert (await client.get(base + "/diagnostics")).json() == before
        page.once("dialog", lambda dialog: dialog.accept())
        await save.click()
        await pw.expect(page.get_by_text("Разрешения сохранены.")).to_be_visible()
    after = (await client.get(base + "/diagnostics")).json()
    assert after["version"] == before["version"] + 1
    assert "model" in after["permissions"] and after["poll_interval_seconds"] == 360
    assert (
        await client.put(base + "/permissions", headers=csrf(client), json=body)
    ).status_code == 409


async def test_recovered_backup_keeps_attempt_and_current_state(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await _owner(client)
    now = utc_now()
    day = (now.date() - timedelta(days=1)).isoformat()
    job_id = uuid4()
    lease = uuid4()
    async with database_sessions.begin() as session:
        session.add(
            Job(
                id=job_id,
                kind=BACKUP_JOB_KIND,
                idempotency_key=day,
                payload={"day": day},
                state=JobState.SUCCEEDED,
                available_at=now,
                attempts=2,
                max_attempts=3,
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        for number, state in enumerate((AttemptState.RETRY, AttemptState.SUCCEEDED), 1):
            session.add(
                JobAttempt(
                    job_id=job_id,
                    number=number,
                    state=state,
                    lease_token=lease if number == 1 else uuid4(),
                    started_at=now,
                    finished_at=now,
                    lease_expires_at=now + timedelta(minutes=1),
                    error_code="handler_error" if number == 1 else None,
                )
            )
    status = (await client.get("/api/v1/system")).json()
    assert status["backup_complete"] and status["backup_day"] == day
    assert status["failed"] == 0
    for path in ("jobs", "errors"):
        url = "/api/v1/system/" + path
        assert (await client.get(url, params={"job_id": str(uuid4())})).json() == []
        response = await client.get(url, params={"job_id": str(job_id)})
        assert str(lease) not in response.text
        [record] = response.json()
        if path == "jobs":
            assert record["state"] == "succeeded" and record["error"] is None
        else:
            assert record["state"] == "retry" and record["error"] == "handler_error"
            assert record["current_state"] == "succeeded"
    [backup] = (await client.get("/api/v1/system/jobs?group=backups")).json()
    assert backup["backup_day"] == day and backup["attempts"] == 2


async def test_reports_system_journal_and_accounts(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    owner = await _owner(client)
    now = utc_now()
    async with database_sessions.begin() as session:
        for number in range(14):
            session.add(
                Job(
                    id=uuid4(),
                    kind="private.fixture.kind",
                    idempotency_key=f"secret-{number}",
                    payload={"secret": "session-secret"},
                    state=JobState.QUEUED,
                    available_at=now,
                    attempts=0,
                    max_attempts=3,
                    created_at=now,
                    updated_at=now,
                )
            )
        for n, state in enumerate(("settled", "reserved", "cancelled", "settled")):
            session.add(
                AiUsage(
                    id=uuid4(),
                    reserved_at=now,
                    task="development_news",
                    model="test-model",
                    prompt_version="writer-v3",
                    schema_version=1,
                    maximum_microusd=20000 if n != 3 else None,
                    status=state,
                    settled_at=now if n != 1 else None,
                    actual_microusd=[7500, None, 0, None][n],
                    input_tokens=11 if state == "settled" else None,
                    output_tokens=15 if state == "settled" else None,
                )
            )
    for group in ("model", "day", "call"):
        response = await client.get(
            "/api/v1/analytics/ai-spending/details",
            params={"group_by": group, "include_total": True},
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Total-Count"] == ("4" if group == "call" else "1")
        data = response.json()
        assert sum(r["actual_microusd"] for r in data) == 7500
        assert sum(r["reserved_microusd"] for r in data) == 20000
        assert sum(r["unpriced"] for r in data) == 1
        assert sum(r["input_tokens"] for r in data) == 22
    jobs = await client.get("/api/v1/system/jobs?include_total=true&limit=12&offset=12")
    assert jobs.headers["X-Total-Count"] == "14" and len(jobs.json()) == 2
    assert "secret" not in jobs.text and "private.fixture" not in jobs.text
    async with _editor_page(client) as page:
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))

        async def goto(path: str) -> None:
            await page.goto(str(client.base_url.join("/manage/" + path)))

        await goto("system")
        await pw.expect(
            page.locator(".inspection-figures").get_by_text("Готовы к запуску")
        ).to_contain_text("14")
        await page.locator("summary", has_text="Задания").click()
        next_page = page.get_by_role("navigation", name="Задания", exact=True)
        await next_page.get_by_role("button", name="Вперёд").click()
        await pw.expect(next_page).to_contain_text("Страница 2 из 2")
        job_id = jobs.json()[0]["id"]
        await page.get_by_role("searchbox", name="Идентификатор задания").fill(job_id)
        await page.get_by_role("button", name="Показать", exact=True).click()
        await pw.expect(next_page).to_contain_text("Страница 1 из 1")
        await pw.expect(page.get_by_text("Задание " + job_id)).to_be_visible()
        await page.locator("summary", has_text="Аудит").click()
        await pw.expect(page.get_by_role("navigation", name="Аудит", exact=True)).to_be_visible()
        await goto("selection")
        await pw.expect(page.get_by_text("Нет решений по этим условиям.")).to_have_count(2)
        await goto("reports")
        await page.locator("summary", has_text="Детализация расходов").click()
        await pw.expect(page.get_by_text("Запросов 4 ·", exact=False)).to_be_visible()
        await goto("settings/users")
        await page.locator("summary", has_text="owner").click()
        await page.get_by_role("button", name="Сеансы и приглашение").click()
        await pw.expect(page.get_by_text("Сеансы браузера · 1", exact=False)).to_be_visible()
        assert not failures
    target = f"/api/v1/auth/actors/{owner}/sessions"
    assert (await client.delete(target)).status_code == 403
    assert (await client.delete(target, headers=csrf(client))).status_code == 204
    assert (await client.get("/api/v1/auth/session")).status_code == 401


async def test_distribution_opens_all_schedules_and_controls_only_selected_destination(
    editorial_client: AsyncClient,
) -> None:
    from typing import Any
    from urllib.parse import urlsplit

    client = editorial_client
    await _owner(client)
    draft, approval = str(uuid4()), str(uuid4())
    path = "/api/v1/distribution/" + draft
    instant = "2035-01-17T11:00:00Z"
    row = {
        "kind": "own",
        "title": "Тестовое расписание",
        "draft_id": draft,
        "approval_id": approval,
        "scheduled_at": instant,
    }
    targets = [
        {
            "destination_id": str(uuid4()),
            "platform_name": "Пример",
            "language": lang,
            "url": "https://example.test/" + lang,
        }
        for lang in ("ru", "en", "sr-Latn")
    ]
    attempts: list[dict[str, Any]] = [
        {
            "approval_id": approval,
            "destination_id": t["destination_id"],
            "destination_url": t["url"],
            "intent_id": str(uuid4()),
            "attempt_id": str(uuid4()),
            "send_number": 1,
            "attempt_state": state,
            "can_retry": state == "absent",
            "can_reconcile": state == "unknown",
            "can_verify_link": state == "unknown",
        }
        for t, state in zip(targets[1:], ("absent", "unknown"), strict=True)
    ]
    changes = []

    async def respond(route: Any) -> None:
        req = route.request
        url = urlsplit(req.url)
        if url.path == "/api/v1/distribution/schedules":
            await route.fulfill(json=[row], headers={"X-Total-Count": "1"})
        elif url.path.startswith(path) and req.method != "GET":
            changes.append(
                (req.method, url.path, req.post_data_json if req.post_data else url.query)
            )
            await route.fulfill(status=204)
        elif url.path == path + "/schedule":
            await route.fulfill(
                json={
                    **row,
                    "automatic_targets": targets,
                    "approval_current": True,
                    "destinations": [
                        {
                            "platform": "Архив",
                            "language": "ru",
                            "state": "published",
                            "url": "https://example.test/past",
                            "publication_url": "https://example.test/past/1",
                        }
                    ],
                }
            )
        elif url.path == path + "/automatic":
            await route.fulfill(json=attempts)
        else:
            await route.fallback()

    async with _editor_page(client) as page:
        await page.route("**/api/v1/distribution/**", respond)
        await page.goto(str(client.base_url.join("/manage/distribution")))
        await page.locator("summary", has_text="Расписания всех площадок").click()
        open_panel = page.get_by_role("button", name="Расписание и отправки")
        await open_panel.click()
        cancel = page.get_by_role("button", name="Отменить отправку")
        await pw.expect(cancel).to_have_count(1)
        await pw.expect(page.get_by_text("История ручной отправки · Опубликовано")).to_be_visible()
        await pw.expect(
            page.get_by_role("link", name="https://example.test/past/1")
        ).to_be_visible()
        await pw.expect(page.get_by_role("button", name="Перенести выпуск")).to_have_count(0)
        await pw.expect(page.get_by_role("button", name="Проверить по ссылке")).to_have_count(1)
        page.once("dialog", lambda dialog: dialog.accept())
        await cancel.click()
        await pw.expect(open_panel).to_be_visible()
        assert changes == [
            (
                "DELETE",
                path + "/destinations/" + targets[0]["destination_id"] + "/automatic",
                "expected_approval_id=" + approval,
            )
        ]
        await open_panel.click()
        page.once("dialog", lambda dialog: dialog.accept())
        await page.get_by_role("button", name="Повторить отправку").click()
        await pw.expect(open_panel).to_be_visible()
        assert changes[-1] == (
            "POST",
            path + "/automatic/" + attempts[0]["intent_id"] + "/retry",
            {"attempt_id": attempts[0]["attempt_id"], "send_number": 1},
        )
        attempts.clear()
        await open_panel.click()
        await page.get_by_label("Время для всех площадок", exact=False).fill("2036-01-17T12:00")
        await page.get_by_role("button", name="Перенести выпуск").click()
        await pw.expect(open_panel).to_be_visible()
        assert changes[-1][:2] == ("PUT", path + "/schedule")
        assert changes[-1][2]["expected_scheduled_at"] == instant
        assert changes[-1][2]["approval_id"] == approval
