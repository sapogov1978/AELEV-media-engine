from collections.abc import Mapping
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.ai.story_examples import COUNTEREXAMPLES, EXAMPLES
from aelev_media_engine.editorial.development_news import (
    DevelopmentSelection,
    DevelopmentSelectionRequest,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.story_context import background, document_context, related_stories
from aelev_media_engine.editorial.story_quality import (
    ContextCitation,
    ContextFragment,
    RelatedStory,
    StoryReview,
)
from aelev_media_engine.source_adapters.contracts import AdapterResponse
from aelev_media_engine.source_adapters.github.source import GitHubWebReader

_BASE = "https://github.com/example/demo/blob/" + "1" * 40 + "/"
_LINK = _BASE + "CHANGELOG.md#L20-L42"


def test_brief_required_only_for_a_post() -> None:
    claim = "Задание потеряно после перезапуска."
    r = DevelopmentSelectionRequest(Language.RU, _LINK, datetime.now(UTC), claim, ())
    empty = DevelopmentSelection(
        action="PUBLISH", brief=None, reason=claim, evidence_excerpt=claim, merge_with=None
    )
    with pytest.raises(ValueError, match="задание"):
        empty.check(r)
    brief = dict.fromkeys(("assumption", "motivation", "gain", "consequence", "lesson"), claim)
    good = DevelopmentSelection.model_validate({**empty.model_dump(), "brief": brief})
    good.check(r)
    with pytest.raises(ValueError, match="задание"):
        good.model_copy(update={"action": "DIGEST"}).check(r)
    with pytest.raises(ValidationError):
        DevelopmentSelection.model_validate(
            {**empty.model_dump(), "brief": {**brief, "lesson": " "}}
        )


def test_weights_and_hard_checks() -> None:
    quality = StoryReview(
        interest=100,
        clarity=90,
        usefulness=80,
        gain=70,
        style=60,
        headline=50,
        supported=True,
        advice_fits=True,
        duplicate_of=None,
        feedback="Нужно улучшить заголовок.",
    )
    assert quality.score == 81 and not quality.accepted
    good = quality.model_copy(update={"style": 100})
    assert good.score == 87 and good.accepted
    for update in ({"supported": False}, {"advice_fits": False}, {"duplicate_of": 1}):
        assert not good.model_copy(update=update).accepted
    with pytest.raises(ValueError):
        good.model_copy(update={"duplicate_of": 1}).check(())
    with pytest.raises(ValidationError):
        StoryReview.model_validate({**quality.model_dump(), "style": 101})
    assert len(EXAMPLES) == 9 and all(len(e.split("\n\n")) == 5 for e in EXAMPLES)
    assert len(COUNTEREXAMPLES) >= 3


def test_review_settings_and_independent_reasoning() -> None:
    roles = OpenAISettings().development
    assert roles.reviewer_model == roles.writer_model == roles.editor_model == "gpt-6.2-sol"
    assert (
        roles.review_effort() == roles.effort(editor=True) == roles.effort(editor=False) == "xhigh"
    )
    custom = OpenAISettings(
        development_reviewer_model="gpt-6-luna", development_reviewer_effort="none"
    )
    assert custom.development.review_effort() == "none"
    assert custom.development.effort(editor=False) == "xhigh"
    with pytest.raises(ValidationError):
        OpenAISettings(development_reviewer_effort="none")


async def test_only_pinned_same_project_docs_with_exact_citations() -> None:
    paths = []

    async def fetch(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        assert url.startswith("https://raw.githubusercontent.com/example/demo/" + "1" * 40 + "/")
        paths.append(url)
        body = {
            "README.md": "# Demo\n[Очередь](docs/queue.md) "
            "[Очередь](https://evil.test/doc.md) [Очередь](docs/../../bad.md)",
            "SPEC.md": "Описание продукта",
            "docs/adr/README.md": "[Очередь](0025-delivery.md)",
            "docs/adr/0025-delivery.md": "# ADR\nОчередь хранит подтверждение доставки в базе.",
            "docs/queue.md": "Очередь принимает только новые задания.",
        }[url.split("1" * 40 + "/")[1]]
        return AdapterResponse(200, {}, body.encode(), url)

    reader = GitHubWebReader(fetch, fetch)
    assert not await document_context(reader, _LINK.replace("1" * 40, "main"), "Очередь")
    assert not await document_context(reader, _LINK.replace("github.com", "example.com"), "Очередь")
    assert not paths
    docs = await document_context(reader, _LINK, "Очередь доставки")
    assert len(paths) == 5
    nested = _LINK.replace("CHANGELOG.md", "docs/CHANGELOG.md")
    assert await document_context(reader, nested, "Очередь доставки") == docs
    assert any(p.url == _BASE + "docs/queue.md#L1" for p in docs)
    citation = ContextCitation(
        fragment=2, claim="Очередь сохраняет ответ.", quote="хранит подтверждение доставки"
    )
    citation.check(docs)
    for i in (1, 7):
        with pytest.raises(ValueError):
            citation.model_copy(update={"fragment": i}).check(docs)
    prior = ContextFragment(url=_LINK, text="Очередь доставки пропускала задание.")
    assert background(docs, (prior,), "Очередь доставки") == (*docs, prior)
    assert background(docs, (prior,), "Чужой материал") == docs


def test_deduplication_searches_beyond_the_most_recent_project() -> None:
    target = RelatedStory(title="Другой проект", summary="Ошибка правила для CVE-2026-12345")
    unrelated = RelatedStory(title="Сеть", summary="Адрес узла")
    ranked = related_stories([unrelated] * 70 + [target], "Проверка пакета CVE-2026-12345")
    assert ranked[0] == target and len(ranked) == 24
