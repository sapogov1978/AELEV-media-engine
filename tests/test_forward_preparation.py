from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from test_editorial_bot_ingress import _origin
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, login

from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.editorial.models import MaterialLanguage
from aelev_media_engine.editorial_bot.forward_preparation import (
    FORWARD_PREPARATION_KIND,
    ForwardCommentRequest,
    ForwardCommentResult,
    build_forward_preparation_handler,
    enqueue_forward_preparation,
    read_forward_preparation,
)
from aelev_media_engine.editorial_bot.input_state import begin_input
from aelev_media_engine.editorial_bot.intake import accept_forwarded_post, find_forwarded_draft
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.sources.schemas import SourceDraft
from aelev_media_engine.sources.service import register_source
from aelev_media_engine.worker import run_batch

_URL = "https://t.me/markets/187"
_ARTICLE = "https://research.example/test?utm_source=telegram"
_TEXT = (
    "Авторы сравнили работу торговой стратегии на нескольких участках рынка. "
    "Открытые результаты показывают, как отделить устойчивый эффект от удачного совпадения."
)


def _widget(identifier: int, published: datetime, body: str) -> str:
    return (
        f'<div class="tgme_widget_message" data-post="markets/{identifier}">'
        f'<div class="tgme_widget_message_text">{body}</div>'
        f'<a class="tgme_widget_message_date" href="https://t.me/markets/{identifier}">'
        f'<time datetime="{published.isoformat()}">date</time></a></div>'
    )


async def test_forward_material_requires_the_exact_card_and_original_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = datetime(2026, 12, 5, 10, tzinfo=UTC)
    html = _widget(188, published, "Текст соседней карточки")

    async def page(url: str) -> str:
        assert url == f"{_URL}?embed=1"
        return html

    monkeypatch.setattr(material_probe, "fetch_material_page", page)
    assert await material_probe.read_forwarded_telegram_material(_URL, published) is None
    exact = _widget(187, published, _TEXT)
    html += exact
    read = await material_probe.read_forwarded_telegram_material(_URL, published)
    assert read == material_probe.TelegramMaterial(_TEXT, ())
    assert (
        await material_probe.read_forwarded_telegram_material(_URL, published.replace(day=4))
        is None
    )
    html += exact
    assert await material_probe.read_forwarded_telegram_material(_URL, published) is None
    html = exact.replace(_TEXT, _widget(188, published, _TEXT))
    assert await material_probe.read_forwarded_telegram_material(_URL, published) is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    "workflow",
    ["ready", "article", "blocked", "manual", "manual_after", "transient", "unavailable"],
)
async def test_forward_job_respects_source_policy_and_manual_input(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    workflow: Literal[
        "ready", "article", "blocked", "manual", "manual_after", "transient", "unavailable"
    ],
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    published = utc_now().replace(microsecond=0)
    async with database_sessions.begin() as session:
        post = await accept_forwarded_post(session, editor, 500, _origin(published), now=utc_now())
        assert post is not None
        post_id = post.id
        await enqueue_forward_preparation(session, post, now=utc_now())
        await enqueue_forward_preparation(session, post, now=utc_now())
        if workflow == "blocked":
            await register_source(
                session,
                SourceDraft(
                    adapter="telegram",
                    external_id="@markets",
                    url="https://t.me/markets",
                    display_name="Markets",
                ),
                principal=editor,
            )
        elif workflow == "manual":
            await begin_input(
                session,
                editor.actor_id,
                "compose_body",
                {"kind": "forward", "subject": str(post_id), "body": "Комментарий редактора"},
                now=utc_now(),
            )
        assert await read_forward_preparation(session, post) == "queued"

    reads = 0

    async def page(url: str) -> str | None:
        nonlocal reads
        reads += 1
        if workflow == "unavailable" or (workflow == "transient" and reads == 1):
            assert url == f"{_URL}?embed=1"
            return None
        assert workflow in {"ready", "article", "manual_after", "transient"}
        if url == _ARTICLE:
            assert workflow == "article"
            return (
                '<html lang="en"><article>The authors compare the performance of a trading '
                "strategy across several markets. The results help readers understand how to "
                "distinguish a stable effect from a coincidence.</article></html>"
            )
        assert url == f"{_URL}?embed=1"
        body = _TEXT + f'<a href="{_ARTICLE}">Статья</a>'
        if workflow != "article":
            body += '<a href="https://other.example/test">Приложение</a>'
        return _widget(187, published, body)

    monkeypatch.setattr(material_probe, "fetch_material_page", page)

    class Provider:
        async def propose_forward_comment(
            self, request: ForwardCommentRequest, admit: ModelAdmission
        ) -> ForwardCommentResult:
            assert (
                workflow in {"ready", "article", "manual_after", "transient"}
                and request.source_url == _URL
            )
            assert request.text.startswith(_TEXT)
            assert await admit()
            if workflow == "manual_after":
                async with database_sessions.begin() as session:
                    await begin_input(
                        session,
                        editor.actor_id,
                        "compose_body",
                        {
                            "kind": "forward",
                            "subject": str(post_id),
                            "body": "Комментарий редактора",
                        },
                        now=utc_now(),
                    )
            return ForwardCommentResult(
                title="Полезный эксперимент",
                text="Этот пример помогает оценить устойчивость результата.",
                evidence_excerpt="отделить устойчивый эффект от удачного совпадения",
            )

    handlers = {FORWARD_PREPARATION_KIND: build_forward_preparation_handler(Provider())}
    result = await run_batch(database_sessions, handlers, max_jobs=1)
    if workflow in {"transient", "unavailable"}:
        async with database_sessions() as session:
            assert await read_forward_preparation(session, post) == "queued"
        retries = 2 if workflow == "unavailable" else 1
        for retry in range(1, retries + 1):
            now = utc_now() + timedelta(minutes=retry * 2)

            def clock(moment: datetime = now) -> datetime:
                return moment

            await run_batch(
                database_sessions,
                handlers,
                max_jobs=1,
                clock=clock,
            )
        assert reads == retries + 1
    async with database_sessions() as session:
        draft = await find_forwarded_draft(session, editor, post)
        checks = (await session.scalars(select(Job).where(Job.kind == FACT_CHECK_KIND))).all()
        success = workflow in {"ready", "article", "transient"}
        status = {
            "blocked": "blocked",
            "manual": "queued",
            "manual_after": "queued",
            "unavailable": "unavailable",
        }.get(workflow, "ready")
        assert await read_forward_preparation(session, post) == status
        if not success:
            assert draft is None and not checks
        else:
            assert draft is not None and draft.source_url == _URL
            assert draft.article_url == (_ARTICLE if workflow == "article" else None)
            assert draft.material_language is (
                MaterialLanguage.EN if workflow == "article" else MaterialLanguage.RU
            )
            assert [check.payload["draft_id"] for check in checks] == [str(draft.id)]
    assert result.claimed == 1
