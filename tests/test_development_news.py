import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_inbound import NOW, TICK_SECRET, _client, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    DevelopmentNewsRequest,
    DevelopmentNewsResult,
    DevelopmentSelection,
    DevelopmentSelectionRequest,
    DevelopmentStory,
    EditorialAction,
    PriorChange,
    StoryReviewRequest,
)
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.story_quality import StoryBrief, StoryReview
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import claim_next, utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.source_adapters.contracts import SourceBatch
from aelev_media_engine.source_adapters.github.source import _changelog_records
from aelev_media_engine.source_sync import _import_read, _snapshot
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    current_development_revisions,
    import_source_batch,
    register_source,
    revoke_source_access,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

_PROPOSALS = "/api/v1/content/development-proposals"
_TECHNICAL = "Версия 0.2.2. Сборки AMD64 и ARM64. Исправлена запятая."
_GOAL = "Редакции нужно доставить пост в каждый канал один раз."
_PROBLEM = "После перезапуска подписчики могли получить дубликат."
_CAUSE = "Очередь Media Engine хранила подтверждения в памяти."
_SOLUTION = "Разработчики стали записывать подтверждения в базу данных."
_NEWS_TEXT = (
    "После перезапуска обработчик читает из базы список каналов, которые уже получили пост. "
    "Если первый канал подтвердил приём, обработчик пропускает его и сразу переходит ко второму."
)
_GAIN = "Редакция может продолжить выпуск без повторной рассылки."
_REASON = "Проверка без перезапуска пропустит потерю подтверждений."
_ADVICE = "Остановите обработчик между отправками и проверьте, что после запуска нет дублей."
_IMPACT = f"{_REASON} {_ADVICE}"
_EFFECT = f"{_GOAL} {_PROBLEM} {_CAUSE} {_SOLUTION} {_NEWS_TEXT} {_GAIN}"
_ANALYSIS = frozenset({SourceOperation.MODEL, SourceOperation.STORE})


_BRIEF = StoryBrief(
    assumption=_PROBLEM, motivation=_GOAL, consequence=_CAUSE, gain=_GAIN, lesson=_ADVICE
)


class _Provider:
    def __init__(self) -> None:
        self.calls: list[DevelopmentSelectionRequest] = []
        self.reviews: list[StoryReviewRequest] = []
        self.marks: list[StoryReview] = []
        self.writes: list[DevelopmentNewsRequest] = []
        self.action: EditorialAction = "PUBLISH"
        self.before_admission: Callable[[], Awaitable[None]] | None = None
        self.before_reply: Callable[[], Awaitable[None]] | None = None
        self.quote = _EFFECT
        self.text = _NEWS_TEXT
        self.insufficient_evidence = False

    async def select_development_news(
        self, request: DevelopmentSelectionRequest, admit: ModelAdmission
    ) -> DevelopmentSelection | None:
        if self.before_admission is not None:
            await self.before_admission()
        if not await admit():
            return None
        self.calls.append(request)
        if self.before_reply is not None:
            await self.before_reply()
        action: EditorialAction = "SKIP" if request.text == _TECHNICAL else self.action
        excerpt = _EFFECT if request.text.endswith(_EFFECT) else request.text
        return DevelopmentSelection(
            action=action,
            brief=_BRIEF if action == "PUBLISH" else None,
            reason="Причина отбора записи.",
            merge_with=1 if action == "MERGE" else None,
            evidence_excerpt=None if action == "SKIP" else excerpt,
        )

    async def review_development_news(
        self, request: StoryReviewRequest, admit: ModelAdmission
    ) -> StoryReview | None:
        if not await admit():
            return None
        self.reviews.append(request)
        if self.before_reply:
            await self.before_reply()
        if self.marks:
            return self.marks.pop(0)
        return StoryReview(
            interest=85,
            clarity=85,
            usefulness=85,
            gain=85,
            style=85,
            headline=85,
            supported=True,
            advice_fits=True,
            duplicate_of=None,
            feedback="Причина подтверждена исходными данными.",
        )

    async def propose_development_news(
        self, request: DevelopmentNewsRequest, admit: ModelAdmission
    ) -> DevelopmentNewsResult | None:
        if not await admit():
            return None
        self.writes.append(request)
        if self.before_reply is not None:
            await self.before_reply()
        if self.insufficient_evidence:
            return DevelopmentNewsResult(
                language=request.language,
                assessment="unconfirmed_impact",
                story=None,
                evidence_excerpt=None,
            )
        return DevelopmentNewsResult(
            language=request.language,
            assessment="significant",
            evidence_excerpt=self.quote,
            story=DevelopmentStory(
                context_citations=[],
                title="Выпуск выдерживает перезапуск",
                goal=_GOAL,
                problem=_PROBLEM,
                cause=_CAUSE,
                solution=_SOLUTION,
                current_behavior=self.text,
                project_gain=_GAIN,
                advice_reason=_REASON,
                advice=_ADVICE,
                cause_excerpt=_CAUSE,
                solution_excerpt=_SOLUTION,
                gain_excerpt=_GAIN,
            ),
        )


@pytest.fixture
async def editorial(
    migrated_schema: Settings,
) -> AsyncIterator[tuple[AsyncClient, _Provider]]:
    provider = _Provider()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        development_news_provider=provider,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client, provider


async def _source(
    session: AsyncSession, editor: Principal, index: int, *, model_allowed: bool = True
) -> Source:
    source = await register_source(
        session,
        SourceDraft(
            kind=SourceKind.DEVELOPMENT,
            adapter="github",
            url=f"https://github.com/aelev/repo-{index}/blob/main/CHANGELOG.md",
            display_name=f"AELEV Repo {index}",
            external_id=str(index + 100),
        ),
        principal=editor,
    )
    await update_source(
        session,
        source.id,
        SourceUpdate(
            access=SourceAccess.PUBLIC,
            permissions=_ANALYSIS if model_allowed else frozenset({SourceOperation.STORE}),
        ),
        editor,
    )
    return await set_source_enabled(session, source.id, True, editor, kind=SourceKind.DEVELOPMENT)


def _event(source: Source, body: str, *, days_ago: int, name: str) -> SourceImportEvent:
    return SourceImportEvent(
        external_id=name,
        revision="revision",
        url=source.url.replace("/main/", f"/{'a' * 40}/") + "#L5-L8",
        published_at=utc_now() - timedelta(days=days_ago),
        text=body,
    )


async def _tick(client: AsyncClient) -> None:
    headers = _tick_headers(str(uuid4()), drift=int((utc_now() - NOW).total_seconds()))
    reply = await client.post("/internal/tick", headers=headers)
    assert reply.status_code == 200, reply.text


@pytest.mark.postgres
async def test_signed_tick_filters_ready_repositories_while_other_histories_are_imported(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        sources = [
            await _source(session, editor, index, model_allowed=index != 2) for index in range(4)
        ]
        old = _event(sources[0], _TECHNICAL, days_ago=40, name="builds")
        new = _event(sources[1], _EFFECT, days_ago=30, name="recovery")
        denied = _event(sources[2], "Текст без допуска модели.", days_ago=50, name="no-model")
        partial = _event(sources[3], _EFFECT, days_ago=60, name="partial-history")
        for source, event in zip(sources, (old, new, denied, partial), strict=True):
            await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(event,),
                    next_cursor="initial",
                    advance_cursor=True,
                ),
            )
    await _tick(client)
    assert provider.calls == []
    assert (await client.get(_PROPOSALS)).json() == []

    async with database_sessions.begin() as session:
        for source in sources[:3]:
            await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(),
                    expected_cursor="initial",
                    next_cursor="done",
                    advance_cursor=True,
                    initial_complete=True,
                ),
            )
    await _tick(client)
    results = (await client.get(_PROPOSALS)).json()
    assert [(item["status"], item["draft_id"]) for item in results] == [("skip", None)]
    assert results[0]["source_url"] == old.url
    await _tick(client)
    await _tick(client)
    results = (await client.get(_PROPOSALS)).json()
    assert [item["status"] for item in results] == ["skip", "draft_created"]
    assert [request.url for request in provider.calls] == [old.url, new.url]
    assert [request.url for request in provider.writes] == [new.url]
    assert provider.writes[0].excerpt == _EFFECT
    assert not provider.calls[1].previous
    created = results[1]
    assert created["editor_action"] == "PUBLISH"
    assert created["editor_reason"] == provider.writes[0].reason
    assert created["automatic"] and created["language"] == "ru"
    draft = await client.get(f"/api/v1/content/{created['draft_id']}")
    assert draft.json()["source_url"] == new.url and draft.json()["reader_impact"] == _IMPACT
    assert draft.status_code == 200
    assert draft.json()["revisions"][0]["title"] == "Выпуск выдерживает перезапуск"
    assert draft.json()["revisions"][0]["text"].split("\n\n") == [
        f"{_GOAL} {_PROBLEM} {_CAUSE}",
        _SOLUTION,
        f"{_NEWS_TEXT} {_GAIN}",
        _IMPACT,
    ]
    assert provider.writes[0].prompt_version == "writer-v9"
    assert all(request.prompt_version == "editor-v5" for request in provider.calls)
    review = await client.get(f"/api/v1/content/{created['draft_id']}/review")
    assert not review.json()["original_decision"]
    async with database_sessions() as session:
        stored_sources = await session.scalars(
            select(SourceRevision.url).where(SourceRevision.url.in_((old.url, denied.url)))
        )
        assert set(stored_sources) == {old.url, denied.url}
        [stored] = list(await session.scalars(select(Draft)))
        assert stored.owner_id == editor.actor_id


@pytest.mark.postgres
async def test_reread_after_grant_creates_draft_once_and_preserves_old_observation(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        await update_source(session, source.id, SourceUpdate(permissions=frozenset()), editor)
        event = _event(source, _EFFECT, days_ago=1, name="recovery")
        original_read = SourceImportBatch(
            source_id=source.id,
            records=(event,),
            advance_cursor=True,
            next_cursor="same-github-commit",
            initial_complete=True,
        )
        imported = await import_source_batch(session, original_read)
        historical_id = imported.records[0].revision_id
        await update_source(session, source.id, SourceUpdate(permissions=_ANALYSIS), editor)
        assert source.cursor is None
        assert source.last_read_at is None
        replay = await import_source_batch(session, original_read)
        revision_id = replay.records[0].revision_id
        assert replay.records[0].created and revision_id != historical_id
        assert (await session.get_one(SourceRevision, historical_id)).text is None
        assert (await session.get_one(SourceRevision, revision_id)).text == _EFFECT
        duplicate = await import_source_batch(session, original_read)
        assert not duplicate.records[0].created and duplicate.records[0].revision_id == revision_id

    legacy = await client.post(
        _PROPOSALS, headers=csrf(client), json={"source_revision_id": str(historical_id)}
    )
    assert legacy.status_code == 409
    await _tick(client)
    await _tick(client)
    assert len(provider.calls) == 1
    [draft] = (await client.get("/api/v1/content", params={"source_group": "internal"})).json()
    assert draft["source_revision_id"] == str(revision_id)


@pytest.mark.postgres
@pytest.mark.parametrize("before_send", [True, False])
async def test_manual_news_rejects_unobserved_model_permission_and_revoked_policy(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    before_send: bool,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        unavailable = await _source(session, editor, 1, model_allowed=False)
        available = await _source(session, editor, 2)
        records = []
        for source in (unavailable, available):
            imported = await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(_event(source, _EFFECT, days_ago=1, name="recovery"),),
                ),
            )
            records.append({"source_revision_id": str(imported.records[0].revision_id)})
        await update_source(session, unavailable.id, SourceUpdate(permissions=_ANALYSIS), editor)
    await _tick(client)
    denied = await client.post(_PROPOSALS, headers=csrf(client), json=records[0])
    assert denied.status_code == 403

    accepted = await client.post(_PROPOSALS, headers=csrf(client), json=records[1])
    assert accepted.status_code == 202, accepted.text
    replay = await client.post(_PROPOSALS, headers=csrf(client), json=records[1])
    assert replay.json() == accepted.json()
    assert accepted.headers["Location"] == accepted.json()["url"]
    assert provider.calls == []

    async def revoke() -> None:
        async with database_sessions.begin() as session:
            await revoke_source_access(session, available.id)

    if before_send:
        provider.before_admission = revoke
    else:
        provider.before_reply = revoke
    await _tick(client)
    outcome = (await client.get(accepted.headers["Location"])).json()
    assert outcome["status"] == "unavailable" and outcome["draft_id"] is None
    assert len(provider.calls) == (0 if before_send else 1)
    assert (await client.get("/api/v1/content")).json() == []


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("quote", "text"),
    [
        pytest.param("Такого утверждения нет в ченджлоге.", _NEWS_TEXT, id="unknown-quote"),
        pytest.param(None, "Короткий ответ.", id="too-short"),
        pytest.param(None, "Проверка прошла. " * 32, id="padding"),
        pytest.param(None, "Пакет принят.\n\nЗадание перенесено.", id="extra-paragraph"),
        pytest.param(None, "Очередь восстановлена; выпуск можно продолжить.", id="semicolon"),
        pytest.param(
            None,
            "Теперь после любого перезапуска приложение снова может самостоятельно продолжать "
            "выпуск из очереди с последней успешной отправки без повторного размещения "
            "ранее опубликованного поста.",
            id="long-sentence",
        ),
    ],
)
async def test_news_retries_invalid_model_output_without_creating_a_duplicate(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    quote: str | None,
    text: str,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    changelog = _EFFECT
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, changelog, days_ago=1, name="recovery"),),
            ),
        )
    await _tick(client)
    response = await client.post(
        _PROPOSALS,
        headers=csrf(client),
        json={"source_revision_id": str(imported.records[0].revision_id)},
    )
    assert response.status_code == 202
    from aelev_media_engine.publication.models import Platform

    async with database_sessions.begin() as session:
        for key, enabled in (("telegram", True), ("viber", True), ("facebook", False)):
            session.add(Platform(id=uuid4(), name=key, version=1, enabled=enabled, adapter_key=key))
    provider.quote = quote if quote is not None else changelog
    provider.text = text
    handler = build_job_handlers(None, development_news_provider=provider)[DEVELOPMENT_NEWS_KIND]
    handlers = {DEVELOPMENT_NEWS_KIND: handler}
    selected = await run_batch(database_sessions, handlers, max_jobs=1)
    assert selected.succeeded == 1
    queued = (await client.get(response.headers["Location"])).json()
    assert queued["status"] == "queued" and queued["editor_action"] == "PUBLISH"
    rejected = await run_batch(database_sessions, handlers, max_jobs=1)
    short = text == "Короткий ответ."
    assert (rejected.succeeded if short else rejected.failed) == 1
    assert (await client.get("/api/v1/content")).json() == []
    async with database_sessions() as session:
        [job] = list(
            await session.scalars(
                select(Job).where(Job.kind == DEVELOPMENT_NEWS_KIND, Job.state == JobState.QUEUED)
            )
        )
        assert job.state == JobState.QUEUED and job.attempts == (0 if short else 1)
        due_at = job.available_at
    length = provider.writes[0].length
    assert length and length.minimum == 512 and length.maximum == 1024
    provider.quote = changelog
    provider.text = _NEWS_TEXT
    recovered = await run_batch(
        database_sessions,
        handlers,
        clock=lambda: max(due_at, utc_now()),
    )
    if short:
        assert provider.writes[1].feedback and "Получено" in provider.writes[1].feedback
    assert recovered.succeeded == 2
    assert len(provider.calls) == 1
    assert len(provider.writes) == 2 and provider.writes[1].language == Language.RU
    assert (await client.get(response.headers["Location"])).json()["status"] == "draft_created"
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_writer_declines_a_count_without_a_documented_change(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    provider.insufficient_evidence = True
    counts = "Из 15 подтверждённых пакетов действуют 14. Один пакет отозвали после смены условий."
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, counts, days_ago=2, name="counts"),),
                next_cursor="done",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
    await _tick(client)
    await _tick(client)
    [proposal] = (await client.get(_PROPOSALS)).json()
    assert proposal["editor_action"] == "PUBLISH"
    assert proposal["status"] == "unconfirmed_impact"
    assert proposal["draft_id"] is None
    assert len(provider.writes) == 1
    assert (await client.get("/api/v1/content")).json() == []


def test_development_story_requires_the_cause_fix_and_advice() -> None:
    story = dict(
        context_citations=[],
        title="Выпуск после сбоя",
        goal=_GOAL,
        problem=_PROBLEM,
        cause=_CAUSE,
        solution=_SOLUTION,
        current_behavior=_NEWS_TEXT,
        project_gain=_GAIN,
        advice_reason=_REASON,
        advice=_ADVICE,
        cause_excerpt=_CAUSE,
        solution_excerpt=_SOLUTION,
        gain_excerpt=_GAIN,
    )
    for field in story:
        incomplete = story.copy()
        del incomplete[field]
        with pytest.raises(ValueError):
            DevelopmentStory.model_validate(incomplete)
    request = DevelopmentNewsRequest(
        Language.RU, "https://example.org", NOW, _EFFECT, "Восстановление очереди", _EFFECT
    )
    for field in ("cause_excerpt", "solution_excerpt"):
        result = DevelopmentNewsResult(
            language=Language.RU,
            assessment="significant",
            evidence_excerpt=_EFFECT,
            story=DevelopmentStory.model_validate({**story, field: "Цитата из другой новости."}),
        )
        with pytest.raises(ValueError, match="Цитаты автора"):
            result.check(request)

    unrelated = "У другого компонента уменьшился расход памяти."
    request = DevelopmentNewsRequest(
        Language.RU, "https://example.org", NOW, f"{_EFFECT} {unrelated}", "Выпуск", _EFFECT
    )
    result = DevelopmentNewsResult(
        language=Language.RU,
        assessment="significant",
        evidence_excerpt=_EFFECT,
        story=DevelopmentStory.model_validate(
            {**story, "project_gain": unrelated, "gain_excerpt": unrelated}
        ),
    )
    with pytest.raises(ValueError, match="отрывок редактора"):
        result.check(request)


@pytest.mark.postgres
async def test_changelog_rollback_creates_one_new_observation(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, _ = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
    for commit, body, expected in (
        ("a", "A", 1),
        ("b", "B", 2),
        ("c", "A", 3),
        ("d", "A", 3),
        ("e", "B", 4),
        ("f", "A", 5),
    ):
        async with database_sessions.begin() as session:
            source = await session.get_one(Source, source.id)
            records = _changelog_records(
                "# Changelog\n\n## 2026-12-01 · Public API\n\n" + body + "\n",
                source.url.replace("/main/", f"/{commit * 40}/"),
                include_content=True,
            )
            snapshot = _snapshot(source)
            batch = SourceBatch(records, commit * 40, advance_cursor=True, initial_complete=True)
            await _import_read(session, snapshot, batch)
            await _import_read(session, snapshot, batch)
            [current] = await session.scalars(current_development_revisions([source]))
            assert current.text and current.text.endswith(body)
            assert current.observation_number == source.observation_number == expected
            assert source.cursor == commit * 40


@pytest.mark.postgres
async def test_news_links_changes_without_rewriting_or_repeating_a_draft(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    _event(source, "Описание. " * 80 + _EFFECT, days_ago=4, name="recovery"),
                    _event(
                        source, "Проверено восстановление при остановке.", days_ago=3, name="stop"
                    ),
                    _event(source, "Проверен ещё один рабочий сценарий.", days_ago=2, name="case"),
                    _event(source, _TECHNICAL, days_ago=1, name="docs"),
                ),
                next_cursor="done",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
    await _tick(client)
    actions: tuple[EditorialAction, ...] = ("PUBLISH", "MERGE", "DIGEST", "SKIP")
    for action in actions:
        provider.action = action
        await _tick(client)
    proposals = (await client.get(_PROPOSALS)).json()
    assert [item["status"] for item in proposals] == ["draft_created", "merge", "digest", "skip"]
    assert len(provider.writes) == 1
    assert [len(item.previous) for item in provider.calls] == [0, 1, 2, 3]
    assert provider.calls[1].previous[0].excerpt == _EFFECT
    assert proposals[1]["merge_draft_id"] == proposals[0]["draft_id"]
    assert all(item["draft_id"] is None for item in proposals[1:])
    assert (await client.get(_PROPOSALS, params={"editor_action": "DIGEST"})).json() == [
        proposals[2]
    ]
    [draft] = (await client.get("/api/v1/content")).json()
    assert draft["source_revision_id"] == str(imported.records[0].revision_id)
    assert draft["version"] == 1

    journal = "/api/v1/content/selection-journal?kind=development"
    entries = (await client.get(journal)).json()
    assert [item["draft_id"] for item in entries if item["draft_id"]] == [draft["id"]] * 2
    removed = await client.delete(
        f"/api/v1/content/{draft['id']}", headers=csrf(client), params={"version": draft["version"]}
    )
    assert removed.status_code == 204
    await _tick(client)
    assert (await client.get("/api/v1/content")).json() == []
    assert (await client.get(journal)).json() == [item | {"draft_id": None} for item in entries]


@pytest.mark.postgres
async def test_news_response_outlives_batch_and_lease_without_a_duplicate(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id, records=(_event(source, _EFFECT, days_ago=2, name="slow"),)
            ),
        )
    await _tick(client)
    response = await client.post(
        _PROPOSALS,
        headers=csrf(client),
        json={"source_revision_id": str(imported.records[0].revision_id)},
    )
    assert response.status_code == 202
    handlers = build_job_handlers(None, development_news_provider=provider)
    jobs = {DEVELOPMENT_NEWS_KIND: handlers[DEVELOPMENT_NEWS_KIND]}
    duration = timedelta(seconds=1)
    monkeypatch.setattr("aelev_media_engine.inbound._TICK_JOB_LEASE", duration)
    monkeypatch.setattr("aelev_media_engine.inbound._TICK_LEASE_MARGIN", timedelta(0))
    settings = InboundSettings(tick_secret=SecretStr(TICK_SECRET), tick_max_seconds=0.5)

    async def slow_reply() -> None:
        await asyncio.sleep(1.2)
        async with database_sessions.begin() as session:
            assert await claim_next(session, now=utc_now(), lease_for=duration, kinds=jobs) is None
            job = (
                await session.scalars(
                    select(Job).where(
                        Job.kind == DEVELOPMENT_NEWS_KIND, Job.state == JobState.RUNNING
                    )
                )
            ).one()
            attempt = await session.get_one(JobAttempt, (job.id, 1))
            assert job.attempts == 1
            assert attempt.lease_expires_at == job.lease_expires_at
            assert attempt.lease_expires_at > attempt.started_at + duration

    provider.before_reply = slow_reply
    async with _client(settings, migrated_schema, clock=utc_now, job_handlers=jobs) as runner:
        for status in ("queued", "queued", "draft_created"):
            headers = _tick_headers(str(uuid4()), drift=int((utc_now() - NOW).total_seconds()))
            tick = await runner.post("/internal/tick", headers=headers)
            assert tick.status_code == 200, tick.text
            assert tick.json()["succeeded"] == 1 and not tick.json()["timed_out"]
            replay = await runner.post("/internal/tick", headers=headers)
            assert replay.json()["status"] == "duplicate"
            assert (await client.get(response.headers["Location"])).json()["status"] == status
    assert len(provider.calls) == len(provider.writes) == 1
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_revocation_between_selection_and_writing_blocks_the_second_call(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id, records=(_event(source, _EFFECT, days_ago=2, name="recovery"),)
            ),
        )
    await _tick(client)
    response = await client.post(
        _PROPOSALS,
        headers=csrf(client),
        json={"source_revision_id": str(imported.records[0].revision_id)},
    )
    handlers = build_job_handlers(None, development_news_provider=provider)
    jobs = {DEVELOPMENT_NEWS_KIND: handlers[DEVELOPMENT_NEWS_KIND]}
    assert (await run_batch(database_sessions, jobs, max_jobs=1)).succeeded == 1
    async with database_sessions.begin() as session:
        await revoke_source_access(session, source.id)
    await run_batch(database_sessions, jobs)
    assert (await client.get(response.headers["Location"])).json()["status"] == "unavailable"
    assert len(provider.calls) == 1 and not provider.writes


def test_selection_rejects_a_borrowed_quote_and_invalid_link() -> None:
    previous = PriorChange("2026-11-01", _TECHNICAL, None)
    request = DevelopmentSelectionRequest(
        Language.RU, "https://example.org", NOW, _EFFECT, (previous,)
    )
    for action, excerpt, index in (
        ("PUBLISH", _TECHNICAL, None),
        ("DIGEST", None, None),
        ("MERGE", _EFFECT, 1),
        ("MERGE", _EFFECT, 2),
        ("SKIP", None, 1),
    ):
        with pytest.raises(ValueError):
            DevelopmentSelection.model_validate(
                dict(
                    action=action,
                    brief=_BRIEF if action == "PUBLISH" else None,
                    reason="Причина",
                    evidence_excerpt=excerpt,
                    merge_with=index,
                )
            ).check(request)


@pytest.mark.postgres
async def test_editor_migration_preserves_previous_results_and_protects_decisions(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    _event(source, _TECHNICAL, days_ago=2, name="old"),
                    _event(source, _EFFECT, days_ago=1, name="new"),
                ),
            ),
        )
    await _tick(client)
    legacy, pending = [
        await client.post(
            _PROPOSALS, headers=csrf(client), json={"source_revision_id": str(item.revision_id)}
        )
        for item in imported.records
    ]
    previous = "0073_platform_credential_edits"
    run_cli(migrated_schema, "alembic", "downgrade", previous)
    async with database_sessions.begin() as session:
        await session.execute(
            sql_text(
                "UPDATE editorial_development_proposals SET decision='technical_only' WHERE id=:id"
            ),
            {"id": legacy.json()["id"]},
        )
        await session.execute(
            sql_text(
                "UPDATE jobs SET state='succeeded', attempts=1 WHERE id IN "
                "(SELECT job_id FROM editorial_development_proposals "
                "WHERE decision='technical_only')"
            )
        )
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    await _tick(client)
    before = (await client.get(legacy.headers["Location"])).json()
    assert before["status"] == "technical_only" and before["editor_action"] is None
    after = (await client.get(pending.headers["Location"])).json()
    assert after["status"] == "draft_created" and len(provider.calls) == 1
    with pytest.raises(AssertionError, match="Откат удалит данные литературной проверки"):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert after == (await client.get(pending.headers["Location"])).json()


@pytest.mark.postgres
async def test_editor_uses_only_earlier_entries_authorized_at_collection(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1, model_allowed=False)
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    _event(source, "Эта запись закрыта для модели.", days_ago=4, name="closed"),
                ),
            ),
        )
        await update_source(session, source.id, SourceUpdate(permissions=_ANALYSIS), editor)
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    _event(source, _TECHNICAL, days_ago=3, name="permitted"),
                    _event(source, _EFFECT, days_ago=2, name="story"),
                    _event(
                        source, "Другая запись с более поздней датой.", days_ago=1, name="later"
                    ),
                ),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    for _ in range(3):
        await _tick(client)
    assert [entry.text for entry in provider.calls] == [_TECHNICAL, _EFFECT]
    assert not provider.calls[0].previous
    assert [entry.excerpt for entry in provider.calls[1].previous] == [_TECHNICAL]
    assert provider.calls[1].previous[0].draft_id is None


@pytest.mark.postgres
async def test_reselect_archives_automatic_draft_and_reuses_only_active_copy(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    from aelev_media_engine.editorial.models import DevelopmentCover
    from aelev_media_engine.editorial.reselection import reselect_news
    from aelev_media_engine.editorial.service import DraftConflict

    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=3, name="test"),),
                next_cursor="done",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
    await _tick(client)
    await _tick(client)
    [first] = (await client.get("/api/v1/content")).json()
    revisions = {imported.records[0].revision_id}
    batch_id = uuid4()
    async with database_sessions.begin() as session:
        assert await reselect_news(session, editor, revisions, batch_id=batch_id) == 1
        assert await reselect_news(session, editor, revisions, batch_id=batch_id) == 0
        cover = await session.get_one(DevelopmentCover, True)
        cover.sha256, cover.size = "e" * 64, 250
        cover.version, cover.author_id = 1, editor.actor_id
    async with database_sessions.begin() as session:
        with pytest.raises(DraftConflict, match="текущей оценки"):
            await reselect_news(session, editor, revisions, batch_id=uuid4())
    assert (await client.get("/api/v1/content")).json() == []
    assert (await client.get(f"/api/v1/content/{first['id']}")).json()["archived_at"]
    await _tick(client)
    [second] = (await client.get("/api/v1/content")).json()
    journal = await client.get(
        "/api/v1/content/selection-journal",
        params={"kind": "development", "decision": "PUBLISH", "include_total": True},
    )
    assert journal.status_code == 200, journal.text
    assert journal.headers["X-Total-Count"] == "1"
    [item] = journal.json()
    assert item["draft_id"] == second["id"] and item["result"] == "draft_created"
    assert first["id"] != second["id"]
    assert len(provider.calls) == len(provider.writes) == 2
    assert first["source_revision_id"] == second["source_revision_id"]
    async with database_sessions.begin() as session:
        draft = await session.get_one(Draft, UUID(second["id"]))
        assert draft.version == 2  # Автоматическая обложка.
        draft.version += 1
        await session.flush()
        with pytest.raises(DraftConflict, match="неизменённый"):
            await reselect_news(session, editor, revisions, batch_id=uuid4())
        await session.rollback()
    async with database_sessions.begin() as session:
        assert await reselect_news(session, editor, revisions, batch_id=batch_id) == 0
        assert await reselect_news(session, editor, revisions, batch_id=uuid4()) == 1
    provider.action = "SKIP"
    await _tick(client)
    assert len(provider.calls) == 3 and len(provider.writes) == 2
    [row] = (await client.get("/api/v1/content/development")).json()["items"]
    assert row["state"] == "filtered_out" and row["draft_id"] is None


def _rating(mark: int, *, repeat: int | None = None) -> StoryReview:
    return StoryReview(
        interest=mark,
        clarity=mark,
        usefulness=mark,
        gain=mark,
        style=mark,
        headline=mark,
        supported=True,
        advice_fits=True,
        duplicate_of=repeat,
        feedback="Покажите, что произойдёт при перезапуске.",
    )


@pytest.mark.postgres
async def test_reselection_recovers_expired_second_author_without_restarting_the_story(
    editorial: tuple[AsyncClient, _Provider], database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    from aelev_media_engine.editorial.development_news import RESELECT_NEWS_KIND
    from aelev_media_engine.editorial.reselection import reselect_news, run_reselection_revision
    from aelev_media_engine.editorial.service import DraftConflict
    from aelev_media_engine.job_models import AttemptState
    from aelev_media_engine.sources.service import SOURCE_REVISION_KIND, prepare_source_revision

    client, provider = editorial
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 1)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=1, name="resume"),),
                initial_complete=True,
                advance_cursor=True,
                next_cursor="done",
            ),
        )
    revision = imported.records[0].revision_id
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    batch = uuid4()
    async with database_sessions.begin() as session:
        await reselect_news(session, editor, {revision}, batch_id=batch)
    handler = build_job_handlers(None, development_news_provider=provider)[RESELECT_NEWS_KIND]
    with pytest.raises(DraftConflict, match="этому запуску"):
        await run_reselection_revision(database_sessions, handler, revision, batch_id=uuid4())

    offset = timedelta()
    lock = asyncio.Lock()
    provider.marks = [_rating(84), _rating(85)]

    async def suspend() -> None:
        nonlocal offset
        if len(provider.writes) == 2 and not lock.locked():
            # Второй обработчик не может забрать запрос, пока автор ждёт ответ.
            other = await run_batch(database_sessions, {RESELECT_NEWS_KIND: handler}, max_jobs=1)
            assert other.claimed == 0
            # Во время второго ответа автора компьютер спал дольше срока аренды.
            offset = timedelta(minutes=8)
            provider.before_reply = None

    provider.before_reply = suspend
    async with asyncio.timeout(10):
        decision = await run_reselection_revision(
            database_sessions,
            handler,
            revision,
            batch_id=batch,
            clock=lambda: utc_now() + offset,
            review_lock=lock,
        )
    assert decision == "draft_created"
    assert (
        await run_reselection_revision(database_sessions, handler, revision, batch_id=batch)
        == decision
    )
    assert len(provider.calls) == 1
    assert len(provider.writes) == 3 and provider.writes[1] == provider.writes[2]
    assert len(provider.reviews) == 2
    assert len((await client.get("/api/v1/content")).json()) == 1
    async with database_sessions() as session:
        states = list(
            await session.scalars(
                select(JobAttempt.state)
                .join(Job, Job.id == JobAttempt.job_id)
                .where(Job.kind == RESELECT_NEWS_KIND, Job.idempotency_key.startswith("author:2:"))
                .order_by(JobAttempt.number)
            )
        )
    assert states == [AttemptState.EXPIRED, AttemptState.SUCCEEDED]


async def _queue_story(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    index: int,
    *,
    visible: bool = True,
) -> Source:
    from aelev_media_engine.editorial.development_news import queue_development_proposal
    from aelev_media_engine.sources.service import SOURCE_REVISION_KIND, prepare_source_revision

    editor = await editor_principal(client, sessions)
    async with sessions.begin() as s:
        source = await _source(s, editor, index)
        if visible:
            await update_source(
                s, source.id, SourceUpdate(permissions=_ANALYSIS | {SourceOperation.VIEW}), editor
            )
        imported = await import_source_batch(
            s,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=1, name=f"story{index}"),),
                initial_complete=True,
                advance_cursor=True,
                next_cursor="first",
            ),
        )
        rid = imported.records[0].revision_id
        assert rid
    await run_batch(sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    async with sessions.begin() as s:
        await queue_development_proposal(s, editor, rid, Language.RU)
    return source


@pytest.mark.postgres
async def test_literary_review_checkpoints_and_cross_project_duplicates(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client, provider = editorial
    await _queue_story(client, database_sessions, 1)
    provider.marks = [_rating(84), _rating(85)]
    jobs = {
        DEVELOPMENT_NEWS_KIND: build_job_handlers(None, development_news_provider=provider)[
            DEVELOPMENT_NEWS_KIND
        ]
    }
    for _ in range(4):
        assert (await run_batch(database_sessions, jobs, max_jobs=1)).succeeded == 1
        assert (await client.get("/api/v1/content")).json() == []
    assert len(provider.calls) == len(provider.reviews) == 1
    one, two = provider.writes
    assert one.brief == two.brief == _BRIEF
    assert one.feedback is None and two.feedback == _rating(84).feedback
    assert two.previous_text and _GOAL in two.previous_text

    async def unavailable() -> None:
        raise TimeoutError

    provider.before_reply = unavailable
    assert (await run_batch(database_sessions, jobs, max_jobs=1)).failed == 1
    provider.before_reply = None
    async with database_sessions() as s:
        due = (
            await s.scalars(
                select(Job.available_at).where(
                    Job.kind == DEVELOPMENT_NEWS_KIND, Job.state == JobState.QUEUED
                )
            )
        ).one()
    assert (await run_batch(database_sessions, jobs, clock=lambda: due)).succeeded == 1
    assert len(provider.writes) == 2
    assert len((await client.get("/api/v1/content")).json()) == 1
    path = "/api/v1/content/selection-journal?kind=development"
    [first] = (await client.get(path)).json()
    info = first["quality"]
    assert [r["total"] for r in info["reviews"]] == [84, 85]
    assert info["versions"] == 2 and "candidate" not in info and "context" not in info
    assert info["brief"]["gain"] == _GAIN
    assert {e["quote"] for e in info["evidence"]} == {_CAUSE, _SOLUTION, _GAIN}
    await _queue_story(client, database_sessions, 2, visible=False)
    provider.marks = [_rating(100, repeat=1)]
    assert (await run_batch(database_sessions, jobs)).succeeded == 3
    [related] = provider.reviews[-1].related
    assert related.title == "aelev/repo-1" and _BRIEF.lesson in related.summary
    assert not provider.calls[-1].previous
    second = next(row for row in (await client.get(path)).json() if row["result"] == "duplicate")
    assert second["quality"] is None and second["draft_id"] is None
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_failed_quality_checks_do_not_block_following_news(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client, provider = editorial
    await _queue_story(client, database_sessions, 1)
    provider.marks = [
        _rating(100).model_copy(update={"supported": False}),
        _rating(100).model_copy(update={"advice_fits": False}),
        _rating(83),
    ]
    jobs = {
        DEVELOPMENT_NEWS_KIND: build_job_handlers(None, development_news_provider=provider)[
            DEVELOPMENT_NEWS_KIND
        ]
    }
    assert (await run_batch(database_sessions, jobs)).succeeded == 7
    [first] = (await client.get(_PROPOSALS)).json()
    assert first["status"] == "quality_rejected" and first["draft_id"] is None
    assert len(provider.writes) == len(provider.reviews) == 3
    await _queue_story(client, database_sessions, 2)
    assert (await run_batch(database_sessions, jobs)).succeeded == 3
    assert not provider.reviews[-1].related
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_revocation_while_literary_editor_works_discards_result(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client, provider = editorial
    source = await _queue_story(client, database_sessions, 1)
    jobs = {
        DEVELOPMENT_NEWS_KIND: build_job_handlers(None, development_news_provider=provider)[
            DEVELOPMENT_NEWS_KIND
        ]
    }
    assert (await run_batch(database_sessions, jobs, max_jobs=2)).succeeded == 2
    editor = await editor_principal(client, database_sessions)

    async def revoke() -> None:
        async with database_sessions.begin() as s:
            await update_source(
                s, source.id, SourceUpdate(permissions=frozenset({SourceOperation.STORE})), editor
            )

    provider.before_reply = revoke
    await run_batch(database_sessions, jobs)
    [first] = (await client.get(_PROPOSALS)).json()
    assert first["status"] == "unavailable" and first["draft_id"] is None
    assert len(provider.reviews) == 1


@pytest.mark.postgres
async def test_new_platform_limit_between_writing_and_review(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    from aelev_media_engine.publication.models import Platform

    client, provider = editorial
    await _queue_story(client, database_sessions, 1)
    jobs = {
        DEVELOPMENT_NEWS_KIND: build_job_handlers(None, development_news_provider=provider)[
            DEVELOPMENT_NEWS_KIND
        ]
    }
    provider.text = "Короткий ответ."
    assert (await run_batch(database_sessions, jobs, max_jobs=2)).succeeded == 2
    assert provider.writes[0].length is None
    async with database_sessions.begin() as session:
        session.add(
            Platform(id=uuid4(), name="Telegram", version=1, enabled=True, adapter_key="telegram")
        )
    provider.text = _NEWS_TEXT
    assert (await run_batch(database_sessions, jobs)).succeeded == 3
    assert len(provider.writes) == 2 and len(provider.reviews) == 1
    assert provider.writes[1].feedback and "Получено" in provider.writes[1].feedback
    assert len((await client.get("/api/v1/content")).json()) == 1


@pytest.mark.postgres
async def test_story_migration_preserves_pending_job_and_prevents_loss_of_review(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
) -> None:
    client, provider = editorial
    await _queue_story(client, database_sessions, 1)
    previous = "0078_development_cover"
    pending = (await client.get(_PROPOSALS)).json()
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "downgrade", previous)
    await asyncio.to_thread(run_cli, migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(_PROPOSALS)).json() == pending
    jobs = {
        DEVELOPMENT_NEWS_KIND: build_job_handlers(None, development_news_provider=provider)[
            DEVELOPMENT_NEWS_KIND
        ]
    }
    assert (await run_batch(database_sessions, jobs)).succeeded == 3
    with pytest.raises(AssertionError, match="Откат удалит данные литературной проверки"):
        await asyncio.to_thread(run_cli, migrated_schema, "alembic", "downgrade", previous)
    [proposal] = (await client.get(_PROPOSALS)).json()
    assert proposal["status"] == "draft_created" and proposal["draft_id"]
