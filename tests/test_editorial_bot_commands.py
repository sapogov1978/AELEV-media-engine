from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_editorial_bot_ingress import (
    _EDITOR,
    _HOME_ACTIONS,
    _SECRET,
    _TELEGRAM,
    _VISIBLE_UUID,
    _WEBHOOK,
    _actor,
    _assert_private_copy,
    _bot_buttons,
    _button_payload,
    _callback,
    _message,
    _origin,
)
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_bot_ingress import private_photo_preview as private_photo_preview
from test_editorial_fact_check import _EVIDENCE_URL, Checker, _tick
from test_editorial_translation import TranslationFixture, _record_passed
from test_inbound import TICK_SECRET
from test_publication_targets import Sessions, _release_photo
from test_security_api import (
    _AUTHOR_PASSWORD,
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    _TELEGRAM_USER,
    create_owner,
    csrf,
    login,
)

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review import record_fact_check
from aelev_media_engine.editorial.review_models import CheckVerdict
from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.editorial_bot.forward_preparation import (
    ForwardCommentRequest,
    ForwardCommentResult,
)
from aelev_media_engine.editorial_bot.menu import COMMANDS, SECTIONS
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres


class EditorChat:
    def __init__(self, client: AsyncClient) -> None:
        self.client = client
        self.updates = count(61)

    async def deliver(self, event: dict[str, object], status: int = 200) -> dict[str, Any]:
        response = await self.client.post(_WEBHOOK, headers=_TELEGRAM, json=event)
        assert response.status_code == status, response.text
        answer: dict[str, Any] = response.json()
        _assert_private_copy(answer)
        return answer

    async def type(self, text: str, *, user: int = _EDITOR, **fields: object) -> dict[str, Any]:
        assert not _VISIBLE_UUID.search(text)
        return await self.deliver(_message(next(self.updates), user_id=user, text=text, **fields))

    def button_event(
        self, answer: dict[str, Any], label: str, *, user: int = _EDITOR
    ) -> dict[str, object]:
        return _callback(next(self.updates), _button_payload(answer, label), user=user)

    async def press(
        self, answer: dict[str, Any], label: str, *, user: int = _EDITOR, status: int = 200
    ) -> dict[str, Any]:
        return await self.deliver(self.button_event(answer, label, user=user), status)


async def test_operator_hands_off_an_external_draft_through_bot(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "operator", "operator", _EDITOR)
    await login(client, "operator", _AUTHOR_PASSWORD)
    material = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "title": "Разбор ликвидности",
            "text": "Разбираем методы измерения ликвидности.",
            "url": "https://research.test/liquidity",
            "published_at": utc_now().isoformat(),
        },
    )
    assert material.status_code == 201, material.text
    chat = EditorChat(client)
    home = await chat.type("/start")
    assert {"Посты", "Обзор", "Личный кабинет"} <= _bot_buttons(home).keys()
    assert {"Медиаплан", "Новый пост"}.isdisjoint(_bot_buttons(home))
    posts = await chat.press(home, "Посты")
    external = await chat.press(posts, "Посты из внешних источников")
    queue = await chat.press(external, "Черновики")
    label = next(label for label in _bot_buttons(queue) if label.startswith("Разбор ликвидности"))
    card = await chat.press(queue, label)
    assert "Удалить черновик" not in _bot_buttons(card)
    assert "Передать редактору" in _bot_buttons(card)
    assert "Согласовать комментарий" not in _bot_buttons(card)
    handed_off = await chat.press(card, "Передать редактору")
    assert "Черновик передан редактору" in handed_off["text"]
    assert "Изменить текст" not in _bot_buttons(handed_off)
    path = f"/api/v1/content/{material.json()['id']}"
    assert (await client.get(path)).json()["editor_requested_at"] is not None


async def test_bot_confirms_delete_for_the_displayed_version(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    await login(client, "editor", _AUTHOR_PASSWORD)
    title = "Расчёт комиссии"
    result = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "title": title,
            "text": "Разбираем расчёт комиссии.",
            "url": "https://research.test/fees",
            "published_at": utc_now().isoformat(),
        },
    )
    assert result.status_code == 201
    path = f"/api/v1/content/{result.json()['id']}"
    chat = EditorChat(client)
    posts = await chat.press(await chat.type("/start"), "Посты")
    group = await chat.press(posts, "Посты из внешних источников")
    queue = await chat.press(group, "Черновики")
    label = next(text for text in _bot_buttons(queue) if text.startswith(title))
    card = await chat.press(queue, label)
    confirm = await chat.press(card, "Удалить черновик")
    assert title in confirm["text"]
    card = await chat.press(confirm, "Отмена")
    assert (await client.get(path)).status_code == 200
    old = await chat.press(card, "Удалить черновик")
    updated = await client.patch(
        path,
        headers=csrf(client),
        json={
            "language": "ru",
            "version": result.json()["version"],
            "text": "Обновлённый расчёт.",
        },
    )
    assert updated.status_code == 200, updated.text
    await chat.press(old, "Подтвердить удаление")
    assert (await client.get(path)).status_code == 200
    card = await chat.press(queue, label)
    confirm = await chat.press(card, "Удалить черновик")
    done = await chat.press(confirm, "Подтвердить удаление")
    assert "Черновик удалён" in done["text"]
    assert (await client.get(path)).status_code == 404


_FORWARDED_TEXT = (
    "Researchers compared several forecasting models against a common baseline and reported "
    "the results using samples drawn from different periods of market activity."
)
_FORWARDED_TITLE = "A baseline for comparing models"
_EDITORIAL_COMMENT = "The useful part is the comparison against a common baseline."
_ARTICLE_URL = "https://research.example.test/reports/forecasting-baselines"


class ForwardWriter:
    def __init__(self) -> None:
        self.requests: list[ForwardCommentRequest] = []

    async def propose_forward_comment(
        self, request: ForwardCommentRequest, admit: ModelAdmission
    ) -> ForwardCommentResult:
        assert await admit()
        self.requests.append(request)
        return ForwardCommentResult(
            title=_FORWARDED_TITLE, text=_EDITORIAL_COMMENT, evidence_excerpt=_FORWARDED_TEXT
        )


class ForwardTranslator(TranslationFixture):
    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        title, text = {
            Language.RU: (
                "Базовая модель для сравнения",
                "Полезно сравнить результаты с общей моделью.",
            ),
            Language.SR_LATN: (
                "Osnova za poređenje",
                "Korisno je uporediti rezultate sa zajedničkom osnovom.",
            ),
        }[request.target_language]
        return TranslationResult(target_language=request.target_language, title=title, text=text)


@pytest.fixture(params=[False, True], ids=["telegram-only", "linked-report"])
async def prepared_forward_chat(
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[EditorChat, ForwardWriter, ForwardTranslator, Checker, datetime, str]]:
    published = utc_now().replace(microsecond=0) - timedelta(hours=1)
    link_to_report = request.param
    content = _FORWARDED_TEXT
    if link_to_report:
        content = (
            'New results on <a href="https://research.example.test/dashboard">the dashboard</a>.'
            f'<br><br><b>Explore the full recap:</b> <a href="{_ARTICLE_URL}">{_ARTICLE_URL}</a>'
        )

    async def fetch(url: str) -> str:
        if link_to_report and url == _ARTICLE_URL:
            return (
                '<html lang="en"><head><title>Forecasting baselines</title></head>'
                f"<body><article><p>{_FORWARDED_TEXT}</p></article></body></html>"
            )
        assert url == "https://t.me/markets/187?embed=1"
        return (
            '<div data-post="Markets/188"><div class="tgme_widget_message_text">'
            "Unrelated neighbouring post.</div></div>"
            '<div data-post="Markets/187"><div class="tgme_widget_message_text">'
            f"{content}</div>"
            '<a class="tgme_widget_message_date" href="https://t.me/Markets/187">'
            f'<time datetime="{published.isoformat()}"></time></a></div>'
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    monkeypatch.setattr(material_probe, "fetch_linked_article_page", fetch)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", "AELEVFixtureEditorialBot")
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.delenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", raising=False)
    writer, translator, checker = ForwardWriter(), ForwardTranslator(), Checker()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        translation_provider=translator,
        fact_check_provider=checker,
        forward_comment_provider=writer,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        await _actor(client, "editor", "editor", _EDITOR)
        yield (
            EditorChat(client),
            writer,
            translator,
            checker,
            published,
            _ARTICLE_URL if link_to_report else "https://t.me/markets/187",
        )


@pytest.mark.usefixtures("daily_backup_done", "private_photo_preview")
async def test_forward_prepares_comment_checks_facts_and_shows_release_preview(
    monkeypatch: pytest.MonkeyPatch,
    prepared_forward_chat: tuple[
        EditorChat, ForwardWriter, ForwardTranslator, Checker, datetime, str
    ],
) -> None:
    chat, writer, translator, checker, published, report_url = prepared_forward_chat
    origin = _origin(published)
    receipt = await chat.deliver(_message(next(chat.updates), forward_origin=origin))
    assert "Материал в очереди" in receipt["text"]
    assert "Открыть оригинал" in _bot_buttons(receipt)
    assert len(writer.requests) == len(checker.checks) == 1
    assert _FORWARDED_TEXT in writer.requests[0].text
    assert "Unrelated neighbouring post" not in writer.requests[0].text
    assert not translator.requests

    forwarded = await chat.press(receipt, "Обновить")
    comment = await chat.press(forwarded, "Открыть черновик")
    assert _EDITORIAL_COMMENT in comment["text"]
    assert "факты проверены" in comment["text"]
    preview_languages = await chat.press(comment, "Предпросмотр в Telegram")
    send = AsyncMock(return_value=1)
    monkeypatch.setattr("aelev_media_engine.editorial_bot.commands.send_private_post_preview", send)
    receipt_preview = await chat.press(preview_languages, "Английский")
    assert "Предпросмотр отправлен" in receipt_preview["text"]
    send.assert_awaited_once()
    assert send.await_args
    _, chat_id, post = send.await_args.args
    shown = {
        "chat_id": chat_id,
        "reply_markup": send.await_args.kwargs["reply_markup"],
        **post.parameters(),
    }
    assert (
        shown["text"]
        == f"{_FORWARDED_TITLE}\n\n{_EDITORIAL_COMMENT} ({_EVIDENCE_URL})\n\n{report_url}"
    )
    assert shown["entities"] == [{"type": "bold", "offset": 0, "length": len(_FORWARDED_TITLE)}]
    assert shown["chat_id"] == _EDITOR
    assert {
        "Согласовать комментарий",
        "Согласовать комментарий без ссылок фактчекинга",
        "Не согласовано",
    } <= _bot_buttons(shown).keys()
    result = await chat.press(shown, "Проверка фактов")
    assert _EDITORIAL_COMMENT not in result["text"]
    assert "Подтверждено · 1" in result["text"]
    detail = await chat.press(result, "Английский")
    assert "Утверждение 1 из 1 · Подтверждено" in detail["text"]
    assert _EVIDENCE_URL not in detail["text"]
    assert _bot_buttons(detail)["Источник · sec.gov"]["url"] == _EVIDENCE_URL
    assert (await chat.press(detail, "Итоги проверки"))["text"] == result["text"]

    original = await chat.press(shown, "Согласовать комментарий без ссылок фактчекинга")
    assert "Готовим переводы" in original["text"]
    assert "Согласовать выпуск" not in _bot_buttons(original)
    await _tick(chat.client, succeeded=4)
    assert len(translator.requests) == 2
    localized = await chat.press(original, "Обновить")
    assert "Согласовать тексты" in _bot_buttons(localized)
    report = await chat.press(localized, "Проверка фактов")
    assert {"Русский", "Английский", "Сербский латиницей"} <= _bot_buttons(report).keys()
    localized_detail = await chat.press(report, "Сербский латиницей")
    assert "Сербский латиницей" in localized_detail["text"]
    stale = await chat.press(detail, "Итоги проверки")
    assert "устарела" in stale["text"]
    texts = await chat.press(localized, "Согласовать тексты без ссылок фактчекинга")
    release = await chat.press(texts, "Подготовить выпуск")
    assert "Согласовать выпуск" not in _bot_buttons(release)
    assert "Добавьте фото" in release["text"]
    from test_editorial_images import _jpeg

    card = await chat.press(release, "Открыть черновик")
    add = await chat.press(card, "Фото")
    assert "Пришлите фото" in add["text"]
    upload = await chat.deliver(_message(next(chat.updates), photo=[{"file_id": "fixture"}]))
    monkeypatch.setattr(
        "aelev_media_engine.editorial_bot.commands.read_telegram_photo",
        AsyncMock(return_value=(_jpeg(), "image/jpeg")),
    )
    updated = await chat.press(upload, "Сохранить")
    assert "Фото сохранено" in updated["text"]
    texts = await chat.press(updated, "Согласовать тексты без ссылок фактчекинга")
    release = await chat.press(texts, "Подготовить выпуск")
    assert "Согласовать выпуск" in _bot_buttons(release)
    assert _EVIDENCE_URL not in release["text"]
    approved = await chat.press(release, "Согласовать выпуск")
    assert "Пост в очереди" in approved["text"]

    repeated = await chat.deliver(_message(next(chat.updates), forward_origin=origin))
    assert "Открыть черновик" in _bot_buttons(repeated)
    assert len(writer.requests) == 1
    assert len((await chat.client.get("/api/v1/content")).json()) == 1


@pytest.mark.usefixtures("daily_backup_done")
async def test_forward_warning_does_not_require_reason_without_fact_citations(
    prepared_forward_chat: tuple[
        EditorChat, ForwardWriter, ForwardTranslator, Checker, datetime, str
    ],
) -> None:
    chat, _, translator, checker, published, _ = prepared_forward_chat
    checker.link = None
    receipt = await chat.deliver(_message(next(chat.updates), forward_origin=_origin(published)))
    card = await chat.press(await chat.press(receipt, "Обновить"), "Открыть черновик")
    assert "есть замечания" in card["text"]

    preview = await chat.press(card, "Предпросмотр в Telegram")
    shown = await chat.press(preview, "Английский")
    original = await chat.press(shown, "Согласовать комментарий без ссылок фактчекинга")
    assert "Готовим переводы" in original["text"]
    await _tick(chat.client, succeeded=4)
    assert len(translator.requests) == 2
    localized = await chat.press(original, "Обновить")
    texts = await chat.press(localized, "Согласовать тексты без ссылок фактчекинга")
    assert "Подготовить выпуск" in _bot_buttons(texts)

    [draft] = (await chat.client.get("/api/v1/content")).json()
    review = (await chat.client.get(f"/api/v1/content/{draft['id']}/review")).json()
    for key in ("original_decision", "decision"):
        assert review[key]["decision"] == "accepted"
        assert review[key]["reason"] is None
        assert review[key]["include_fact_citations"] is False
    assert all(item["report"]["verdict"] == "warning" for item in review["languages"].values())


async def test_native_menu_opens_the_top_level_sections(editorial_bot_client: AsyncClient) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    chat = EditorChat(client)
    sections = (
        "internal_sources",
        "external_sources",
        "platforms",
        "tags",
        "languages",
        "reports",
        "users",
    )
    for command in sections:
        answer = await chat.type(f"/{command}", user=_TELEGRAM_USER)
        heading = "Отчёт" if command == "reports" else COMMANDS[command].title
        assert answer["text"].startswith(heading)
        assert any("callback_data" in control for control in _bot_buttons(answer).values())
        assert all(
            "/manage/" not in control.get("url", "") for control in _bot_buttons(answer).values()
        )
    assert list(SECTIONS) == [
        "overview",
        "internal_sources",
        "external_sources",
        "tags",
        "posts",
        "distribution",
        "reports",
        "settings",
        "profile",
    ]
    settings = await chat.type("/settings", user=_TELEGRAM_USER)
    assert {
        "Параметры системы",
        "Пользователи",
        "Языки редакции",
        "Площадки и адаптеры",
    } <= _bot_buttons(settings).keys()
    cover = await chat.press(settings, "Обложка новостей разработки", user=_TELEGRAM_USER)
    assert "JPEG до 1 МБ" in cover["text"]
    platforms = await chat.press(settings, "Площадки и адаптеры", user=_TELEGRAM_USER)
    assert {"Добавить площадку", "Заявки на адаптеры"} <= _bot_buttons(platforms).keys()
    assert "Пользователи" not in _bot_buttons(await chat.type("/settings"))

    assert "Недостаточно полномочий" in (await chat.type("/users"))["text"]
    assert "приглашения" in (await chat.type("/platforms", user=_EDITOR + 1))["text"]
    posts = await chat.type("/posts")
    assert {
        "Посты из внутренних источников",
        "Посты из внешних источников",
        "Лента",
        "Скисшие посты",
        "Написать свой пост",
    } <= _bot_buttons(posts).keys()
    assert "Согласование выпуска" in (await chat.type("/approvals"))["text"]
    assert "Общие настройки выпуска" in _bot_buttons(await chat.type("/distribution"))


async def test_operator_adds_a_language_and_sets_primary_in_bot(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "operator", "operator", _EDITOR)
    await login(client, "operator", _AUTHOR_PASSWORD)
    chat = EditorChat(client)
    opened = await chat.type("/languages")
    choices = await chat.press(opened, "Добавить язык")
    await chat.press(choices, "Ввести код языка")
    profile = await chat.type("pt-BR")
    option = next(
        label
        for label in _bot_buttons(profile)
        if label.startswith("Основной") and "pt-BR" in label
    )
    await chat.press(profile, option)
    configured = (await client.get("/api/v1/content/languages")).json()
    assert configured["primary_language"] == "pt-BR"
    assert configured["languages"] == ["pt-BR", "ru", "sr-Latn", "en"]

    updated = await client.put(
        "/api/v1/content/languages",
        headers=csrf(client),
        json={
            "expected_version": configured["version"],
            "primary_language": "pt-BR",
            "languages": [*configured["languages"], "de", "fr", "es", "nl", "ja", "ar"],
        },
    )
    assert updated.status_code == 200, updated.text
    await login(client, "owner", _OWNER_PASSWORD)
    await chat.type("/new", user=_TELEGRAM_USER)
    title = await chat.type("Обзор рынка", user=_TELEGRAM_USER)
    await chat.press(title, "Далее", user=_TELEGRAM_USER)
    body = await chat.type("Первая публикация с расширенным выбором языков.", user=_TELEGRAM_USER)
    next_page = await chat.press(body, "Следующие языки", user=_TELEGRAM_USER)
    assert "Предыдущие языки" in _bot_buttons(next_page)
    japanese = next(label for label in _bot_buttons(next_page) if "(ja)" in label)
    selected = await chat.press(next_page, japanese, user=_TELEGRAM_USER)
    await chat.press(selected, "Сохранить черновик", user=_TELEGRAM_USER)
    [draft] = (await client.get("/api/v1/content")).json()
    assert draft["language"] == "ja"


async def _stage_warning(sessions: Sessions, draft_id: str, revision_id: str) -> None:
    async with sessions.begin() as session:
        await record_fact_check(
            session,
            draft_id=UUID(draft_id),
            revision_id=UUID(revision_id),
            verdict=CheckVerdict.WARNING,
            findings=[
                {
                    "assertion": "Проверьте график выпуска.",
                    "verdict": CheckVerdict.WARNING,
                    "note": "Требует проверки редактором.",
                    "evidence_urls": [],
                },
                {
                    "assertion": "Проверьте время выхода поста.",
                    "verdict": CheckVerdict.WARNING,
                    "note": "Расписание ещё не сверили с источником.",
                    "evidence_urls": [],
                },
            ],
        )


@pytest.mark.usefixtures("private_photo_preview")
async def test_linked_editor_creates_and_schedules_a_post_from_buttons(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    await _actor(client, "editor-two", "editor", _EDITOR + 1)
    await _actor(client, "operator", "operator", _EDITOR + 2)
    await login(client, "editor", _AUTHOR_PASSWORD)
    chat = EditorChat(client)

    home = await chat.type("/start")
    assert _HOME_ACTIONS <= _bot_buttons(home).keys()
    await chat.type("/help")
    posts = await chat.press(home, "Посты")
    own = await chat.press(posts, "Написать свой пост")
    foreign = await chat.press(own, "Новый пост", user=_EDITOR + 1)
    assert "устарела" in foreign["text"]
    denied = await chat.press(own, "Новый пост", user=_EDITOR + 2)
    assert "устарела" in denied["text"]

    title_step = await chat.press(own, "Новый пост")
    assert "заголовок" in title_step["text"].casefold()
    name = await chat.type("Порядок выпуска")
    stale_title = await chat.press(title_step, "Без заголовка")
    assert "изменился" in stale_title["text"] or "устарела" in stale_title["text"]
    body_step = await chat.press(name, "Далее")
    assert "текст" in body_step["text"].casefold()
    body = await chat.type("Редактор готовит расписание и проверяет время выхода нового поста.")
    selected_language = await chat.press(body, "Русский")
    save_event = chat.button_event(selected_language, "Сохранить черновик")
    created = await chat.deliver(save_event)
    assert await chat.deliver(save_event) == {"status": "duplicate"}
    assert "Порядок выпуска" in created["text"]

    [saved] = (await client.get("/api/v1/content")).json()
    draft_id = saved["id"]
    assert saved["language"] == "ru" and saved["title"] == "Порядок выпуска"
    draft_url = f"/api/v1/content/{draft_id}"
    details = (await client.get(draft_url)).json()
    assert details["author_approved"]
    review_url = f"{draft_url}/review"
    status = (await client.get(review_url)).json()
    assert status["stage"] == "original" and status["original_decision"] is None
    assert status["decision"] is None
    proof = await chat.press(created, "Проверить факты")
    assert "провер" in proof["text"].casefold()
    await _stage_warning(database_sessions, draft_id, details["revisions"][0]["id"])

    review = await chat.press(created, "Тексты и факты")
    assert "Редактор готовит расписание" in review["text"]
    assert "Проверьте график выпуска." not in review["text"]
    report = await chat.press(review, "Проверка фактов")
    assert "Не подтверждено · 2" in report["text"]
    detail = await chat.press(report, "Русский")
    assert "Проверьте график выпуска." in detail["text"]
    assert "Требует проверки редактором." in detail["text"]
    following = await chat.press(detail, "Далее")
    assert "Проверьте время выхода поста." in following["text"]
    assert (await chat.press(following, "Назад"))["text"] == detail["text"]
    assert "Утвердить с обоснованием" not in _bot_buttons(review)
    edit = await chat.press(created, "Изменить текст")
    edit_title = await chat.press(edit, "Русский")
    await chat.press(edit_title, "Далее")
    revised_body = await chat.type("Уточнили срок выпуска. Редакция подготовила новый план.")
    edited = await chat.press(revised_body, "Сохранить черновик")
    details = (await client.get(draft_url)).json()
    assert details["revisions"][0]["text"].startswith("Уточнили срок выпуска.")
    await _stage_warning(database_sessions, draft_id, details["revisions"][0]["id"])

    assert (await client.get(review_url)).json()["original_decision"] is None
    review = await chat.press(edited, "Тексты и факты")
    accepted = await chat.press(review, "Утвердить оригинал")
    assert "Оригинал утверждён" in accepted["text"]
    assert (await client.get(review_url)).json()["original_decision"]["decision"] == "accepted"

    await _release_photo(client, database_sessions, draft_id)
    # Редактор подготовил переводы вручную.
    for language, localized_text in (
        ("en", "We adjusted the release time."),
        ("sr-Latn", "Uskladili smo vreme objavljivanja."),
    ):
        details = (await client.get(draft_url)).json()
        localized = await client.patch(
            draft_url,
            headers=csrf(client),
            json={
                "version": details["version"],
                "language": language,
                "title": f"Plan {language}",
                "text": localized_text,
            },
        )
        assert localized.status_code == 200, localized.text
        revision = next(
            item for item in localized.json()["revisions"] if item["language"] == language
        )
        await _record_passed(database_sessions, UUID(draft_id), UUID(revision["id"]))

    localized_review = await chat.press(edited, "Тексты и факты")
    assert "We adjusted the release time." in localized_review["text"]
    assert "Uskladili smo vreme objavljivanja." in localized_review["text"]
    assert (await client.get(review_url)).json()["decision"] is None
    rendered = await chat.press(localized_review, "Подготовить выпуск")
    assert "площадки" in rendered["text"].casefold()
    await chat.press(rendered, "Выбрать время")
    local = (utc_now().astimezone(ZoneInfo("Europe/Belgrade")) + timedelta(days=2)).replace(
        hour=12, minute=30, second=0, microsecond=0
    )
    scheduled = local.astimezone(UTC)
    scheduled_preview = await chat.type(local.strftime("%d.%m.%Y %H:%M"))
    assert f"{local:%d.%m.%Y в %H:%M}" in scheduled_preview["text"]
    assert "Уточнили срок выпуска." in scheduled_preview["text"]
    publish = chat.button_event(scheduled_preview, "Опубликовать в очередь")
    approved = await chat.deliver(publish)
    assert "Пост в очереди" in approved["text"]
    assert await chat.deliver(publish) == {"status": "duplicate"}
    preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert preview["approval"]["current"] is True
    assert preview["selected_platform_names"] == []
    assert preview["approval"]["targets"] == []
    final_review = (await client.get(review_url)).json()
    assert final_review["stage"] == "localized"
    assert final_review["decision"]["decision"] == "accepted"
    schedule = (await client.get(f"/api/v1/distribution/{draft_id}/schedule")).json()
    assert datetime.fromisoformat(schedule["scheduled_at"]) == scheduled


@pytest.mark.usefixtures("private_photo_preview")
async def test_bot_requests_own_translation_only_after_queue_command(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    draft = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={
            "language": "ru",
            "title": "Новый выпуск",
            "text": "Работа редакции.",
            "author_approved": True,
        },
    )
    assert draft.status_code == 201
    draft_id = draft.json()["id"]

    await _release_photo(client, database_sessions, draft_id)

    async def requested_languages() -> list[str]:
        async with database_sessions() as session:
            return list(
                await session.scalars(
                    select(Job.payload["target_language"].as_string()).where(
                        Job.kind == TRANSLATION_KIND,
                        Job.payload["draft_id"].as_string() == draft_id,
                    )
                )
            )

    chat = EditorChat(client)
    listing = await chat.type("/drafts")
    card = await chat.press(
        listing, next(label for label in _bot_buttons(listing) if label.startswith("Новый выпуск"))
    )
    assert "Языки выпуска" not in _bot_buttons(card)
    original = await chat.press(card, "Тексты и факты")
    approved = await chat.press(original, "Утвердить оригинал")
    assert "Готовим переводы" not in approved["text"]
    assert await requested_languages() == []
    picker = await chat.press(approved, "Языки выпуска")
    reduced = await chat.press(picker, "✓ Сербский латиницей")
    prepared = await chat.press(await chat.press(reduced, "К черновику"), "Подготовить выпуск")
    assert "Опубликовать сейчас" not in _bot_buttons(prepared)
    assert await requested_languages() == []
    queued = await chat.press(prepared, "Опубликовать в очередь")
    assert "Пост в очереди" in queued["text"]
    assert await requested_languages() == ["en"]


async def test_draft_search_accepts_another_query_after_no_matches(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    titles = ("Порядок публикации исследований", "Календарь переводов")
    for title in titles:
        saved = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={"language": "ru", "title": title, "text": "Редакция проверяет план работы."},
        )
        assert saved.status_code == 201, saved.text

    chat = EditorChat(client)
    listing = await chat.type("/drafts")
    search = await chat.press(listing, "Найти черновик")
    assert "часть заголовка" in search["text"]

    empty = await chat.type("несуществующий итог")
    assert "нет черновиков" in empty["text"]
    assert "Найти черновик" in _bot_buttons(empty)
    assert all(title not in empty["text"] for title in titles)

    results = await chat.type("публикации")
    assert titles[0] in results["text"] and titles[1] not in results["text"]
    [match] = [label for label in _bot_buttons(results) if label.startswith(titles[0])]
    opened = await chat.press(results, match)
    assert titles[0] in opened["text"]
    assert "Изменить текст" in _bot_buttons(opened)
