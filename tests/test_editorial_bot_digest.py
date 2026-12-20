import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4

import httpcore
import pytest
from conftest import editor_principal
from httpx import AsyncClient
from pydantic import JsonValue, SecretStr
from sqlalchemy import func, select
from test_development_news import _EFFECT, _source
from test_development_news import _event as _development_event
from test_development_release import _draft_news
from test_editorial_api import editorial_client as editorial_client
from test_editorial_selection import _PERMISSIONS, _event, _observe
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, _TELEGRAM_USER, create_owner, csrf, login

from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
from aelev_media_engine.editorial_bot.digest import (
    DIGEST_KIND,
    DigestSendResult,
    DigestSettings,
    _Notification,
    _notification_button,
    _send_to_editor,
    _source_label,
    build_digest_handler,
    enqueue_due_editorial_digest,
)
from aelev_media_engine.editorial_bot.digest_models import EditorialBotDelivery
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security import egress
from aelev_media_engine.security.models import Actor, ActorRole, Role, SecurityAudit
from aelev_media_engine.sources.editorial import EditorialSource
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceImportBatch, SourceKind
from aelev_media_engine.sources.service import import_source_batch, set_source_enabled
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_TOKEN = SecretStr("1:" + "x" * 24)
_WEBHOOK_SECRET = SecretStr("test-editorial-webhook-secret")


def test_digest_settings_accept_local_time_and_json_topics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", _TOKEN.get_secret_value())
    monkeypatch.setenv(
        "AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _WEBHOOK_SECRET.get_secret_value()
    )
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_DIGEST_AT", "07:30")
    monkeypatch.setenv(
        "AELEV_MEDIA_EDITORIAL_BOT_URGENT_TOPICS", '[" Инфраструктура ", "Тема, тег"]'
    )
    settings = DigestSettings.from_environment()
    assert settings.at == time(7, 30) and settings.token == _TOKEN
    assert settings.webhook_secret == _WEBHOOK_SECRET
    assert settings.urgent_topics == {"инфраструктура", "тема, тег"}


@pytest.mark.parametrize("urgent", [False, True])
async def test_bot_transport_uses_official_endpoint_and_reads_provider_cooldown(
    monkeypatch: pytest.MonkeyPatch, urgent: bool
) -> None:
    editor, revision = uuid4(), uuid4()
    notification = (
        _Notification(actor_id=editor, revision_id=revision)
        if urgent
        else _Notification(actor_id=editor, day=datetime(2026, 12, 5, tzinfo=UTC).date())
    )
    button = _notification_button(notification, _WEBHOOK_SECRET)
    assert button is not None
    label = "Открыть материал" if urgent else "Открыть входящие"
    assert button["text"] == label
    callback = button["callback_data"]
    assert isinstance(callback, str) and len(callback.encode()) <= 64
    action = DialogAction.parse(callback)
    assert action == (
        DialogAction("candidate", revision) if urgent else DialogAction("incoming", None)
    )
    secret = _WEBHOOK_SECRET.get_secret_value()
    assert action.verifies(callback, secret.encode(), editor)
    assert not action.verifies(callback, secret.encode(), uuid4())
    assert not action.verifies(callback, b"different-secret", editor)

    async def addresses(_endpoint: object) -> tuple[()]:
        return ()

    @asynccontextmanager
    async def exchange(*_args: object, **request: object) -> AsyncIterator[httpcore.Response]:
        assert request["method"] == "POST"
        assert (
            request["url"] == f"https://api.telegram.org/bot{_TOKEN.get_secret_value()}/sendMessage"
        )
        body = request["content"]
        assert isinstance(body, bytes)
        assert all(value.encode() not in body for value in (secret, str(editor), str(revision)))
        assert json.loads(body) == {
            "chat_id": 1234,
            "text": "Подборка",
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"inline_keyboard": [[button]]},
        }
        assert egress._EXTERNAL_REQUEST.get() is True
        yield httpcore.Response(
            429,
            headers={"retry-after": "25"},
            content=b'{"ok":false,"parameters":{"retry_after":120}}',
        )

    monkeypatch.setattr(egress, "_addresses", addresses)
    monkeypatch.setattr(egress, "_pinned_exchange", exchange)
    assert await _send_to_editor(_TOKEN, 1234, "Подборка", button=button) == DigestSendResult(
        "rate_limited", 120
    )
    assert egress._EXTERNAL_REQUEST.get() is False


def test_long_original_url_does_not_make_source_reference_visible() -> None:
    source = EditorialSource(
        id=uuid4(),
        kind=SourceKind.EXTERNAL,
        url="https://market.example.test/" + "a" * 3500,
        source_name="  Исследование\nликвидности  ",
        published_at=None,
        expires_at=None,
        can_forward=False,
    )
    assert _source_label(source) == "Исследование ликвидности"


async def _add_recipient(
    sessions: Sessions, name: str, telegram_id: int | None, *, enabled: bool, role: Role
) -> UUID:
    actor_id = uuid4()
    async with sessions.begin() as session:
        session.add(
            Actor(
                id=actor_id,
                login=name,
                password_hash="unused",
                telegram_user_id=telegram_id,
                enabled=enabled,
                created_at=utc_now(),
            )
        )
        await session.flush()
        session.add(ActorRole(actor_id=actor_id, role=role))
    return actor_id


async def _schedule(sessions: Sessions, settings: DigestSettings, at: datetime) -> None:
    async with sessions.begin() as session:
        await enqueue_due_editorial_digest(session, at, 20, settings=settings)


async def test_daily_job_is_unique_per_editor_and_local_day_during_repeated_hour(
    database_sessions: Sessions,
) -> None:
    session = database_sessions
    editor = await _add_recipient(session, "active-editor", 1234, enabled=True, role=Role.EDITOR)
    await _add_recipient(session, "unlinked-editor", None, enabled=True, role=Role.EDITOR)
    await _add_recipient(session, "blocked-editor", 1235, enabled=False, role=Role.EDITOR)
    await _add_recipient(session, "linked-author", 1236, enabled=True, role=Role.OPERATOR)
    settings = DigestSettings(token=_TOKEN, at=time(2, 30))
    # В Белграде 02:30 повторяется в день осеннего перевода часов.
    before = datetime(2026, 10, 25, 0, 29, tzinfo=UTC)
    first = before + timedelta(minutes=1)
    second = first + timedelta(hours=1)
    await _schedule(session, settings, before)
    async with session() as reader:
        assert await reader.scalar(select(func.count()).select_from(Job)) == 0
    await asyncio.gather(_schedule(session, settings, first), _schedule(session, settings, first))
    await _schedule(session, settings, second)
    async with session() as reader:
        [job] = (await reader.scalars(select(Job).where(Job.kind == DIGEST_KIND))).all()
        assert job.idempotency_key == f"daily:{editor}:2026-10-25"
        assert job.payload == {"actor_id": str(editor), "day": "2026-10-25"}
    await _schedule(session, settings, second + timedelta(days=1))
    async with session() as reader:
        keys = await reader.scalars(select(Job.idempotency_key).where(Job.kind == DIGEST_KIND))
        assert set(keys) == {f"daily:{editor}:2026-10-25", f"daily:{editor}:2026-10-26"}


async def test_digest_uses_current_candidates_and_alerts_urgent_topic_once(
    editorial_client: AsyncClient, database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    now = utc_now()
    stale_source: UUID | None = None
    urgent_revision_id: UUID | None = None
    async with database_sessions.begin() as session:
        for name, topic, age in (
            ("urgent", "Инфраструктура", 2),
            ("ordinary", "Экономика", 1),
            ("revoked", "Инфраструктура", 1),
        ):
            event = _event(name).model_copy(update={"published_at": now - timedelta(hours=age)})
            source_id, [revision] = await _observe(
                session, editor, name, (event,), permissions=_PERMISSIONS
            )
            source = await session.get_one(Source, source_id)
            session.add(
                EditorialSelection(
                    revision_id=UUID(revision),
                    policy_version=source.policy_version,
                    topic=topic,
                    reason="Причина не входит в уведомление.",
                    created_at=now,
                )
            )
            if name == "revoked":
                stale_source = source_id
            if name == "urgent":
                urgent_revision_id = UUID(revision)
    await run_batch(database_sessions, build_job_handlers(None))

    captured: list[tuple[str, DialogAction]] = []

    async def send(
        _token: SecretStr, chat_id: int, text: str, *, button: dict[str, JsonValue] | None = None
    ) -> DigestSendResult:
        assert chat_id == _TELEGRAM_USER
        assert button is not None and isinstance(data := button["callback_data"], str)
        action = DialogAction.parse(data)
        assert action.verifies(data, _WEBHOOK_SECRET.get_secret_value().encode(), editor.actor_id)
        captured.append((text, action))
        return DigestSendResult("sent")

    monkeypatch.setattr("aelev_media_engine.editorial_bot.digest._send_to_editor", send)
    settings = DigestSettings(
        token=_TOKEN,
        webhook_secret=_WEBHOOK_SECRET,
        at=time(0),
        urgent_topics=frozenset({"инфраструктура"}),
    )
    handlers = {DIGEST_KIND: build_digest_handler(settings, clock=lambda: now)}
    await _schedule(database_sessions, settings, now)
    assert stale_source is not None
    async with database_sessions.begin() as session:
        await set_source_enabled(session, stale_source, False, editor, kind=SourceKind.EXTERNAL)
    evidence = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert evidence.succeeded == 3
    [(daily, daily_action)] = [value for value in captured if value[0].startswith("Подборка")]
    [(urgent, urgent_action)] = [
        value for value in captured if value[0].startswith("Срочный материал")
    ]
    assert urgent_revision_id is not None
    assert daily_action == DialogAction("incoming", None)
    assert urgent_action == DialogAction("candidate", urgent_revision_id)
    assert daily == (
        "Подборка редакции\n\n"
        "Оригиналы на согласовании — 2\n"
        "Новости разработки на проверке — 0\n"
        "Внешние черновики на проверке — 0"
    )
    assert "urgent" in urgent and "ordinary" not in urgent
    assert all("revoked" not in text and "Причина" not in text for text, _ in captured)
    assert all("https://" not in text for text, _ in captured)
    await _schedule(database_sessions, settings, now)
    assert (await run_batch(database_sessions, handlers, clock=lambda: now)).claimed == 0


async def test_daily_totals_cover_all_pages_and_exclude_originals_in_progress(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    now = utc_now()
    settings = DigestSettings(token=_TOKEN, at=time(0))
    messages: list[str] = []

    async def send(_token: SecretStr, _chat_id: int, text: str) -> DigestSendResult:
        messages.append(text)
        return DigestSendResult("sent")

    await _schedule(database_sessions, settings, now)
    async with database_sessions.begin() as session:
        source_id, ids = await _observe(
            session,
            editor,
            "same-source",
            tuple(_event(str(i)) for i in range(38)),
            permissions=_PERMISSIONS,
        )
        source = await session.get_one(Source, source_id)
        for index, revision in enumerate(ids):
            stage = {0: "author", 1: "rejected", 2: "duplicate"}.get(index, "pending")
            session.add(
                EditorialSelection(
                    revision_id=UUID(revision),
                    policy_version=source.policy_version,
                    topic=None if stage == "duplicate" else "Материал",
                    reason="Оригинал",
                    created_at=now,
                    progress={"stage": stage},
                )
            )
        await session.flush()
        for index in range(2):
            session.add(
                EditorialCandidateDecision(
                    revision_id=UUID(ids[index]),
                    policy_version=source.policy_version,
                    decision="accepted" if index == 0 else "rejected",
                    editor_id=editor.actor_id,
                    decided_at=now,
                )
            )
        # Первая новость с черновиком находится за пределами старой выборки из 30 записей.
        repo = await _source(session, editor, 0)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=repo.id,
                records=tuple(
                    _development_event(repo, _EFFECT, days_ago=31 - i, name=f"item-{i}")
                    for i in range(31)
                ),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, build_job_handlers(None), max_jobs=80)
    await _draft_news(client, batch.records[-1].revision_id)
    response = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "url": "https://papers.example.test/article",
            "title": "Исследование",
            "text": "Комментарий редактора.",
            "published_at": (now - timedelta(hours=1)).isoformat(),
        },
    )
    assert response.status_code == 201, response.text
    page = await client.get("/api/v1/content/inbox?kind=external&limit=1&include_total=true")
    assert page.headers["X-Total-Count"] == "36"
    handlers = {DIGEST_KIND: build_digest_handler(settings, sender=send, clock=lambda: now)}
    result = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert result.succeeded == 1
    assert messages == [
        "Подборка редакции\n\n"
        "Оригиналы на согласовании — 35\n"
        "Новости разработки на проверке — 1\n"
        "Внешние черновики на проверке — 1"
    ]


async def test_rate_limit_delays_all_editors_and_unknown_send_is_not_retried(
    database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in (1, 2):
        await _add_recipient(
            database_sessions, f"editor-{index}", index, enabled=True, role=Role.EDITOR
        )

    async def text(*_args: object) -> str:
        return "Подборка"

    monkeypatch.setattr("aelev_media_engine.editorial_bot.digest._notification_text", text)
    now = datetime(2026, 12, 5, 10, tzinfo=UTC)
    attempted: list[int] = []

    async def send(_token: SecretStr, chat_id: int, _text: str) -> DigestSendResult:
        attempted.append(chat_id)
        if len(attempted) == 1:
            return DigestSendResult("rate_limited", retry_after=120)
        if len(attempted) == 2:
            raise TimeoutError
        return DigestSendResult("sent")

    settings = DigestSettings(token=_TOKEN, at=time(0))
    handlers = {DIGEST_KIND: build_digest_handler(settings, sender=send, clock=lambda: now)}
    await _schedule(database_sessions, settings, now)
    limited = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert limited.claimed == limited.failed == 2 and len(attempted) == 1
    now += timedelta(seconds=119)
    assert (await run_batch(database_sessions, handlers, clock=lambda: now)).claimed == 0
    now += timedelta(seconds=1)
    recovery = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert recovery.succeeded == 2 and len(attempted) == 3
    await _schedule(database_sessions, settings, now)
    assert (await run_batch(database_sessions, handlers, clock=lambda: now)).claimed == 0
    async with database_sessions() as session:
        states = await session.scalars(select(EditorialBotDelivery.state))
        assert set(states) == {"unknown", "sent"}
        actions = await session.scalars(select(SecurityAudit.action))
        assert set(actions) == {
            "editorial.digest_reserved",
            "editorial.digest_rate_limited",
            "editorial.digest_unknown",
            "editorial.digest_sent",
        }


async def test_reserved_notification_is_unknown_after_lost_worker_without_resend(
    database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_recipient(
        database_sessions, "editor-stopped-worker", 1234, enabled=True, role=Role.EDITOR
    )

    async def text(*_args: object) -> str:
        return "Подборка"

    monkeypatch.setattr("aelev_media_engine.editorial_bot.digest._notification_text", text)
    now = datetime(2026, 12, 5, 10, tzinfo=UTC)
    attempted = []

    async def lost(_token: SecretStr, chat_id: int, _text: str) -> DigestSendResult:
        attempted.append(chat_id)
        raise asyncio.CancelledError

    settings = DigestSettings(token=_TOKEN, at=time(0))
    handlers = {DIGEST_KIND: build_digest_handler(settings, sender=lost, clock=lambda: now)}
    await _schedule(database_sessions, settings, now)
    with pytest.raises(asyncio.CancelledError):
        await run_batch(database_sessions, handlers, clock=lambda: now)
    async with database_sessions() as session:
        assert await session.scalar(select(EditorialBotDelivery.state)) == "reserved"
    now += timedelta(minutes=2)
    retry = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert retry.succeeded == 1 and attempted == [1234]
    async with database_sessions() as session:
        assert await session.scalar(select(EditorialBotDelivery.state)) == "unknown"
        assert (
            await session.scalar(select(Job.state).where(Job.kind == DIGEST_KIND))
            is JobState.SUCCEEDED
        )
