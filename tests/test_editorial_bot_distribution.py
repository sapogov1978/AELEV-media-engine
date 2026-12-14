from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _SECRET, _actor, _bot_buttons
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Language, MaterialKind
from aelev_media_engine.editorial_bot import dialog_views
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.automatic_operator import ensure_automatic_intent
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.automatic_worker import enqueue_automatic_delivery
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.media_plan import MediaPlan, PlanDestination, PlanEntry
from aelev_media_engine.publication.models import PublicationSchedule
from aelev_media_engine.publication.schemas import Target

pytestmark = pytest.mark.postgres


class _Publisher(PublicationFixturePublisher):
    editor_confirms_delivery = False

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="unknown",
        )

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        raise AssertionError("Сверку запустит отдельный сигнал планировщика")


@pytest.fixture
async def operator(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[EditorChat, _Publisher]]:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.delenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", raising=False)
    publisher = _Publisher()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
        automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        await _actor(client, "distribution-editor", "editor", _EDITOR)
        yield EditorChat(client), publisher


async def test_plan_opens_with_installed_platforms_and_switches_in_chat(
    operator: tuple[EditorChat, _Publisher],
) -> None:
    chat, _ = operator
    client = chat.client
    plan = "/api/v1/content/media-plan"
    assert "Пока нет" in (await chat.type("/distribution"))["text"]
    available = await _register(client, dict(_platform("Первый канал", "one"), adapter="telegram"))
    other = await _register(client, dict(_platform("Второй канал", "two"), adapter="telegram"))
    waiting = await _register(client, _platform("Ожидает адаптер", "pending"))
    disabled = await _register(
        client, dict(_platform("Выключен", "disabled"), adapter="telegram", enabled=False)
    )
    assert {item["id"] for item in (await client.get(f"{plan}/platforms")).json()} == {
        available["id"],
        other["id"],
    }
    for platform in (waiting, disabled):
        assert (await client.get(plan, params={"platform_id": platform["id"]})).status_code == 404
    picker = await chat.type("/plan")
    assert "выберите площадку" in picker["text"]
    buttons = _bot_buttons(picker)
    assert available["name"] in buttons and other["name"] in buttons
    assert waiting["name"] not in buttons and disabled["name"] not in buttons
    first = await chat.press(picker, available["name"])
    assert f"Медиаплан · {available['name']}" in first["text"]
    picker = await chat.press(first, "Сменить площадку")
    second = await chat.press(picker, other["name"])
    assert f"Медиаплан · {other['name']}" in second["text"]
    assert available["name"] not in second["text"]


async def test_plan_shows_approved_title_and_hides_titles_when_source_is_unavailable(
    operator: tuple[EditorChat, _Publisher], monkeypatch: pytest.MonkeyPatch
) -> None:
    chat, _ = operator
    platform = await _register(chat.client, dict(_platform("Канал", "plan"), adapter="telegram"))
    response = await chat.client.get(
        "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
    )
    assert response.status_code == 200
    plan = MediaPlan.model_validate(response.json())
    target = PlanDestination(
        destination_id=uuid4(),
        platform=platform["name"],
        language=Language.RU,
        url="https://example.test/post",
        mode="automatic",
        title="Текст для канала",
    )
    entry = PlanEntry(
        draft_id=uuid4(),
        kind=MaterialKind.EXTERNAL,
        approval_id=None,
        destinations=[target],
        title="Исходный заголовок",
    )
    hidden = entry.model_copy(
        update={
            "title": "Закрытый оригинал",
            "destinations": [target.model_copy(update={"title": "Закрытый выпуск"})],
        }
    )
    plan.unscheduled = [
        entry,
        entry.model_copy(update={"draft_id": uuid4(), "destinations": []}),
        hidden.model_copy(update={"draft_id": uuid4(), "blocker": "source_unavailable"}),
        hidden.model_copy(update={"draft_id": uuid4(), "blocker": "source_not_current"}),
    ]
    monkeypatch.setattr(dialog_views, "read_media_plan", AsyncMock(return_value=plan))
    reply = await chat.press(await chat.type("/distribution"), platform["name"])
    for output in (reply["text"], " ".join(_bot_buttons(reply))):
        assert "Текст для канала" in output and "Исходный заголовок" in output
        assert "Закрытый" not in output


async def test_distribution_settings_are_shared_with_web(
    operator: tuple[EditorChat, _Publisher],
) -> None:
    chat, _ = operator
    api = "/api/v1/distribution"
    menu = await chat.type("/distribution")
    menu = await chat.press(menu, "Общие настройки выпуска")
    assert "Медиаплан" in _bot_buttons(menu)
    assert not any("url" in button for button in _bot_buttons(menu).values())
    paused = await chat.press(menu, "Приостановить выпуск")
    assert "на паузе" in paused["text"]
    assert (await chat.client.get(f"{api}/pause")).json() == {"paused": True}
    assert "устарела" in (await chat.press(menu, "Приостановить выпуск"))["text"]
    active = await chat.press(paused, "Возобновить выпуск")
    assert (await chat.client.get(f"{api}/pause")).json() == {"paused": False}

    await chat.press(active, "Лимит новостей разработки")
    assert "Введите целое число" in (await chat.type("-1"))["text"]
    active = await chat.type("4")
    assert "Лимит новостей разработки сохранён" in active["text"]
    assert (await chat.client.get(f"{api}/development-quota")).json() == {"daily_limit": 4}
    await chat.press(active, "Лимит внешних постов")
    assert "Введите целое число" in (await chat.type("-1"))["text"]
    limit = await chat.type("5")
    assert "Суточный лимит сохранён" in limit["text"]
    assert (await chat.client.get(f"{api}/external-quota")).json()["daily_limit"] == 5
    zones = await chat.press(limit, "Изменить часовой пояс")
    changed = await chat.press(zones, "Белград")
    assert "Europe/Belgrade" in changed["text"]
    limits = (await chat.client.get(f"{api}/external-quota")).json()
    assert limits["timezone"] == "Europe/Belgrade"
    assert limits["daily_limit"] == 5

    await chat.press(changed, "Лимит внешних постов")
    response = await chat.client.put(
        f"{api}/external-quota",
        json={"daily_limit": 6, "timezone": "UTC"},
        headers=csrf(chat.client),
    )
    assert response.status_code == 200
    assert "Настройки выпуска изменились" in (await chat.type("7"))["text"]
    assert (await chat.client.get(f"{api}/external-quota")).json()["daily_limit"] == 6

    pause = await chat.client.put(
        f"{api}/pause",
        params={"expected_paused": "true"},
        json={"paused": True},
        headers=csrf(chat.client),
    )
    assert pause.status_code == 409
    assert (await chat.client.get(f"{api}/pause")).json() == {"paused": False}
    stale = await chat.client.put(
        f"{api}/external-quota",
        params={"expected_daily_limit": 5, "expected_timezone": "Europe/Belgrade"},
        json={"daily_limit": 7, "timezone": "Europe/London"},
        headers=csrf(chat.client),
    )
    assert stale.status_code == 409
    limits = (await chat.client.get(f"{api}/external-quota")).json()
    assert (limits["daily_limit"], limits["timezone"]) == (6, "UTC")
    saved = await chat.client.put(
        f"{api}/external-quota",
        params={"expected_daily_limit": 6, "expected_timezone": "UTC"},
        json={"daily_limit": 7, "timezone": "Europe/London"},
        headers=csrf(chat.client),
    )
    assert saved.status_code == 200


@pytest.mark.parametrize(
    ("future", "editor_confirms"),
    [(True, False), (False, False), (False, True)],
    ids=["cancel-scheduled", "submit-evidence", "confirm-visible"],
)
async def test_distribution_controls_bind_the_exact_destination(
    operator: tuple[EditorChat, _Publisher],
    database_sessions: Sessions,
    future: bool,
    editor_confirms: bool,
) -> None:
    chat, publisher = operator
    publisher.editor_confirms_delivery = editor_confirms
    platform = _platform("Редакционная площадка", "editorial")
    for destination in platform["destinations"]:
        destination["enabled"] = destination["language"] == "en"
    saved = await _register(chat.client, platform)
    await _qualify_fixture_routes(database_sessions, saved)
    draft_id = await _new_draft(chat.client, "Текст проверяемой публикации.")
    await _approve_texts(chat.client, database_sessions, draft_id)
    preview = await _choose(chat.client, draft_id, 0, [platform["name"]])
    approval = await _confirm(chat.client, draft_id, preview["preview_token"])
    api = f"/api/v1/distribution/{draft_id}"
    offset = timedelta(hours=1) if future else -timedelta(minutes=1)
    schedule = await chat.client.put(
        f"{api}/schedule",
        json={"approval_id": approval["id"], "scheduled_at": (utc_now() + offset).isoformat()},
        headers=csrf(chat.client),
    )
    assert schedule.status_code == 200, schedule.text
    [target] = schedule.json()["automatic_targets"]
    if future:
        async with database_sessions.begin() as session:
            plan = await session.get_one(PublicationSchedule, UUID(draft_id))
            await session.refresh(plan, with_for_update=True)
            intent = await ensure_automatic_intent(session, plan, Target.model_validate(target))
            await enqueue_automatic_delivery(session, intent.id, scheduled_at=plan.scheduled_at)
        stale = await chat.client.delete(
            f"{api}/destinations/{target['destination_id']}/automatic",
            params={"expected_approval_id": str(uuid4())},
            headers=csrf(chat.client),
        )
        assert stale.status_code == 409
        [waiting] = (await chat.client.get(f"{api}/automatic")).json()
        assert waiting["attempt_id"] is None and waiting["cancelled_at"] is None
    else:
        await _tick(chat.client)
        assert len(publisher.sent) == 1

    draft_list = await chat.type("/drafts")
    [draft] = [label for label in _bot_buttons(draft_list) if label.startswith("Заголовок · ")]
    card = await chat.press(draft_list, draft)
    status = await chat.press(card, "Статус отправки")
    deliveries = await chat.press(status, "Управлять отправками")
    [destination] = [
        label for label in _bot_buttons(deliveries) if label.startswith(platform["name"])
    ]
    details = await chat.press(deliveries, destination)
    assert "https://editorial.test/en" in details["text"]
    if future:
        confirm = await chat.press(details, "Отменить отправку")
        cancelled = await chat.press(confirm, "Да, отменить")
        assert any("отменена" in label for label in _bot_buttons(cancelled))
        [entry] = (await chat.client.get(f"{api}/automatic")).json()
        assert entry["cancelled_at"] is not None and entry["attempt_id"] is None
        assert not publisher.sent
    elif editor_confirms:
        assert "Сверить результат" not in _bot_buttons(details)
        prompt = await chat.press(details, "Подтвердить публикацию")
        assert "https://editorial.test/en" in prompt["text"]
        confirmed = await chat.press(prompt, "Да, пост виден")
        assert "Публикация подтверждена" in confirmed["text"]
        assert "Подтвердить публикацию" not in _bot_buttons(confirmed)
        assert "устарела" in (await chat.press(prompt, "Да, пост виден"))["text"]
        [done] = (await chat.client.get(f"{api}/automatic")).json()
        assert done["attempt_state"] == "published" and len(publisher.sent) == 1
    else:
        assert "Отменить отправку" not in _bot_buttons(details)
        queued = await chat.press(details, "Сверить результат")
        assert "Сверка поставлена в очередь" in queued["text"]
        await chat.press(queued, "Указать ссылку на пост")
        assert "HTTPS-ссылку" in (await chat.type("не ссылка"))["text"]
        url = "https://editorial.test/en/89"
        assert "Ссылка поставлена на сверку" in (await chat.type(url))["text"]
        [entry] = (await chat.client.get(f"{api}/automatic")).json()
        assert entry["attempt_state"] == "unknown"
        assert not entry["can_confirm"]
        forbidden = await chat.client.post(
            f"{api}/automatic/{entry['intent_id']}/confirm",
            json={"attempt_id": entry["attempt_id"], "send_number": entry["send_number"]},
            headers=csrf(chat.client),
        )
        assert forbidden.status_code == 409
        assert entry["can_reconcile"] is True and entry["can_verify_link"] is True
        async with database_sessions() as session:
            payload = await session.scalar(
                select(Job.payload).where(
                    Job.payload["intent_id"].as_string() == entry["intent_id"],
                    Job.payload["publication_url"].as_string() == url,
                )
            )
        assert payload is not None
        assert len(publisher.sent) == 1
        async with database_sessions.begin() as session:
            attempt = await session.get_one(AutomaticDeliveryAttempt, UUID(entry["attempt_id"]))
            attempt.state = "reserved"
            jobs = await session.scalars(
                select(Job).where(Job.payload["intent_id"].as_string() == entry["intent_id"])
            )
            for job in jobs:
                job.state = JobState.DEAD_LETTER
        [reserved] = (await chat.client.get(f"{api}/automatic")).json()
        assert reserved["can_reconcile"] is True and reserved["can_verify_link"] is False
        refreshed = await chat.press(status, "Управлять отправками")
        [destination] = [
            label for label in _bot_buttons(refreshed) if label.startswith(platform["name"])
        ]
        controls = _bot_buttons(await chat.press(refreshed, destination))
        assert "Сверить результат" in controls
        assert "Указать ссылку на пост" not in controls


async def test_editor_excludes_and_restores_one_news_channel_in_chat(
    operator: tuple[EditorChat, _Publisher], database_sessions: Sessions
) -> None:
    from test_development_release import prepare_channel_selection_draft

    chat, _ = operator
    await _register(chat.client, _platform("Канал", "channel"))
    draft_id = await prepare_channel_selection_draft(chat.client, database_sessions)
    listing = await chat.type("/drafts")
    card = await chat.press(
        listing,
        next(label for label in _bot_buttons(listing) if label.startswith("Очередь выдерживает")),
    )
    preview = await chat.press(card, "Подготовить выпуск")
    options = await chat.press(preview, "Выбрать каналы")
    changed = await chat.press(options, "✓ Канал · Английский")
    assert "□ Канал · Английский" in _bot_buttons(changed)
    assert "✓ Канал · Русский" in _bot_buttons(changed)
    assert "устарела" in (await chat.press(options, "✓ Канал · Английский"))["text"]
    preview = (await chat.client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert {target["language"] for target in preview["targets"]} == {"ru", "sr-Latn"}
    restored = await chat.press(changed, "□ Канал · Английский")
    assert "✓ Канал · Английский" in _bot_buttons(restored)
