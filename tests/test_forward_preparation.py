from datetime import UTC, datetime, timedelta
from html import escape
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
_ARTICLE_TEXT = (
    "The authors compare the performance of a trading strategy across several markets. "
    "The results help readers understand how to distinguish a stable effect from a coincidence."
)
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


def _report_links(marker: str) -> str:
    return (
        '<a href="https://research.example/exchanges">Exchange dashboard</a>'
        '<a href="https://research.example/exchanges/binance">Binance</a>'
        '<a hidden href="https://other.example/reports/hidden">Full report</a><br>'
        f'<b>{marker}</b> <a href="{_ARTICLE}">{_ARTICLE}</a>'
    )


@pytest.mark.parametrize(
    "marker",
    [
        "Explore the full recap:",
        "Полный отчёт:",
        "Pročitajte ceo izveštaj:",
        "Прочитајте цео извештај:",
    ],
)
async def test_explicit_report_wins_over_other_links(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    published = datetime(2026, 12, 5, 10, tzinfo=UTC)
    body = _report_links(marker)

    async def page(url: str) -> str | None:
        if url == f"{_URL}?embed=1":
            return _widget(187, published, body)
        assert url == _ARTICLE
        return None

    monkeypatch.setattr(material_probe, "fetch_material_page", page)
    source = await material_probe.read_forwarded_telegram_material(_URL, published)
    assert source is not None and source.primary_article_url == _ARTICLE
    assert not source.ambiguous_article and len(source.links) == 4
    assert await material_probe.inspect_material(_URL) == (_ARTICLE, None)
    body += f'<br><b>{marker}</b> <a href="https://news.example/reports/different">Report</a>'
    ambiguous = await material_probe.read_forwarded_telegram_material(_URL, published)
    assert ambiguous is not None and ambiguous.ambiguous_article
    assert ambiguous.primary_article_url is None


async def test_article_reader_checks_canonical_identity_and_uses_only_report_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    html = (
        '<html lang="en"><head><title>Market Report</title>'
        '<link rel="canonical" href="https://research.example/test"></head>'
        f"<main><article>{_ARTICLE_TEXT}<aside>Unrelated recommendation</aside>"
        "</article></main></html>"
    )

    async def page(url: str) -> str:
        assert url == _ARTICLE
        return html

    monkeypatch.setattr(material_probe, "fetch_linked_article_page", page)
    article = await material_probe.read_linked_article(_ARTICLE)
    assert article == material_probe.LinkedArticle(
        "Market Report", _ARTICLE_TEXT, MaterialLanguage.EN
    )
    html = html.replace(
        'href="https://research.example/test"', 'href="https://research.example/different"'
    )
    with pytest.raises(material_probe.LinkedArticleUnavailable):
        await material_probe.read_linked_article(_ARTICLE)
    html = html.replace(
        'href="https://research.example/different"', 'href="https://research.example/test"'
    )
    html = html.replace("</main>", f"<article>{_ARTICLE_TEXT}</article></main>")
    with pytest.raises(material_probe.LinkedArticleUnavailable):
        await material_probe.read_linked_article(_ARTICLE)


@pytest.mark.parametrize(
    ("query", "canonical_path", "canonical_query", "accepted"),
    [
        ("?utm_source=tg&amp;utm_medium=message&amp;amp;utm_campaign=article", "/23911", "", True),
        ("?edition=full&amp;utm_medium=message", "/23911", "?edition=full", True),
        ("?edition=full&amp;utm_medium=message", "/23911", "?edition=summary", False),
        ("?utm_source=tg&amp;edition=full", "/23911", "", False),
        ("?utm_source=tg&amp%3Butm_medium=message", "/23911", "", False),
        ("?edition=a&edition=b&amp;utm_medium=message", "/23911", "?edition=b&edition=a", False),
        ("?utm_source=tg&amp;utm_medium=message", "/23912", "", False),
    ],
)
async def test_forwarded_article_preserves_identity_with_escaped_tracking_parameters(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    canonical_path: str,
    canonical_query: str,
    accepted: bool,
) -> None:
    published = datetime(2026, 12, 5, 10, tzinfo=UTC)
    base = "https://research.example/articles"
    original = f"{base}/23911{query}"
    canonical = f"{base}{canonical_path}{canonical_query}"

    async def post_page(url: str) -> str:
        assert url == f"{_URL}?embed=1"
        return _widget(187, published, f'<a href="{escape(original)}">Читать статью</a>')

    async def article_page(url: str) -> str:
        assert url == original
        return (
            '<html lang="en"><head><title>Market Report</title>'
            f'<link rel="canonical" href="{escape(canonical)}"></head>'
            f"<article>{_ARTICLE_TEXT}</article></html>"
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", post_page)
    monkeypatch.setattr(material_probe, "fetch_linked_article_page", article_page)
    material = await material_probe.read_forwarded_telegram_material(_URL, published)
    assert material is not None and material.primary_article_url == original
    if accepted:
        article = await material_probe.read_linked_article(material.primary_article_url)
        assert article.title == "Market Report" and article.text == _ARTICLE_TEXT
    else:
        with pytest.raises(material_probe.LinkedArticleUnavailable):
            await material_probe.read_linked_article(material.primary_article_url)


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
    assert read == material_probe.TelegramMaterial(_TEXT, (), published_at=published)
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
    [
        "ready",
        "article",
        "article_unavailable",
        "article_changed",
        "article_denied",
        "article_bad_evidence",
        "blocked",
        "manual",
        "manual_after",
        "transient",
        "unavailable",
    ],
)
async def test_forward_job_respects_source_policy_and_manual_input(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    workflow: Literal[
        "ready",
        "article",
        "article_unavailable",
        "article_changed",
        "article_denied",
        "article_bad_evidence",
        "blocked",
        "manual",
        "manual_after",
        "transient",
        "unavailable",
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
        elif workflow == "article_denied":
            await register_source(
                session,
                SourceDraft(
                    adapter="manual", external_id="report", url=_ARTICLE, display_name="Report"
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
    article_reads = 0
    article_case = workflow.startswith("article")

    async def page(url: str) -> str | None:
        nonlocal reads
        reads += 1
        if workflow == "unavailable" or (workflow == "transient" and reads == 1):
            assert url == f"{_URL}?embed=1"
            return None
        assert url == f"{_URL}?embed=1"
        body = _TEXT + (
            _report_links("Explore the full recap:")
            if article_case
            else '<a href="https://first.example/test">Открытые данные</a><a href="https://other.example/test">Приложение</a>'
        )
        if workflow == "article_changed" and reads > 1:
            body = body.replace(_ARTICLE, "https://research.example/reports/different")
        return _widget(187, published, body)

    async def article_page(url: str) -> str | None:
        nonlocal article_reads
        article_reads += 1
        assert url == _ARTICLE and workflow != "article_denied"
        if workflow in {"article_unavailable", "article_changed"}:
            return None
        return (
            '<html lang="en"><head><title>Market Report</title></head>'
            f"<article>{_ARTICLE_TEXT}</article></html>"
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", page)
    monkeypatch.setattr(material_probe, "fetch_linked_article_page", article_page)

    class Provider:
        async def propose_forward_comment(
            self, request: ForwardCommentRequest, admit: ModelAdmission
        ) -> ForwardCommentResult:
            assert (
                workflow
                in {"ready", "article", "article_bad_evidence", "manual_after", "transient"}
                and request.source_url == _URL
            )
            if article_case:
                assert request.article_url == _ARTICLE and request.text == _ARTICLE_TEXT
                assert request.title == "Market Report" and request.telegram_text is not None
                assert request.telegram_text.startswith(_TEXT)
            else:
                assert request.text.startswith(_TEXT) and request.article_url is None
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
                evidence_excerpt=(
                    "distinguish a stable effect from a coincidence"
                    if workflow == "article"
                    else "отделить устойчивый эффект от удачного совпадения"
                ),
            )

    handlers = {FORWARD_PREPARATION_KIND: build_forward_preparation_handler(Provider())}
    result = await run_batch(database_sessions, handlers, max_jobs=1)
    if workflow in {"transient", "unavailable", "article_unavailable", "article_changed"}:
        async with database_sessions() as session:
            assert await read_forward_preparation(session, post) == "queued"
        retries = 1 if workflow in {"transient", "article_changed"} else 2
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
        if workflow == "article_unavailable":
            assert article_reads == retries + 1
        if workflow == "article_changed":
            assert article_reads == 1
    async with database_sessions() as session:
        draft = await find_forwarded_draft(session, editor, post)
        checks = (await session.scalars(select(Job).where(Job.kind == FACT_CHECK_KIND))).all()
        success = workflow in {"ready", "article", "transient"}
        status = {
            "blocked": "blocked",
            "manual": "queued",
            "manual_after": "queued",
            "unavailable": "unavailable",
            "article_unavailable": "article_unavailable",
            "article_changed": "needs_editor",
            "article_denied": "blocked",
            "article_bad_evidence": "needs_editor",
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
