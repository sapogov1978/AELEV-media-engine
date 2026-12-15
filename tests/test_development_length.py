from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.ai.editorial import _DEVELOPMENT_STYLE_EXAMPLE
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.material_policy import preserves_story_paragraphs
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import LanguageReviewState
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.development_length import development_length
from aelev_media_engine.publication.models import PublicationVariant
from aelev_media_engine.publication.schemas import PublicationSource, PublicationText, Target
from aelev_media_engine.publication.variants import destination_texts

_SOURCE = "https://example.org/" + "a" * 113


def test_approved_style_example_matches_the_guide_and_photo_limits() -> None:
    guide = Path(__file__).parents[1] / "docs" / "development-news-example.md"
    section = guide.read_text().split("### Образец стиля\n", 1)[1]
    description, title, body = section.split("**", 2)
    assert _DEVELOPMENT_STYLE_EXAMPLE == f"{title}\n\n{body.strip()}"
    assert len(body.strip().split("\n\n")) == 4
    language = Language.RU
    url = description.split("](", 1)[1].split(")", 1)[0]
    length = development_length({"telegram", "whatsapp", "viber"}, language, url)
    assert length is not None
    length.check(language, url, title, body.strip())


def test_photo_range_measures_utf16_prose_and_final_caption_separately() -> None:
    length = development_length({"viber", "telegram", "whatsapp", "reddit"}, Language.RU, _SOURCE)
    assert length and (length.minimum, length.maximum, length.available) == (512, 1024, 876)
    length.check(Language.RU, _SOURCE, "А", "б" * 507 + "😀")
    with pytest.raises(ValueError):
        length.check(Language.RU, _SOURCE, "А", "б" * 508)
    length.check(Language.RU, _SOURCE, "А", "б" * 873)
    with pytest.raises(ValueError):
        length.check(Language.RU, _SOURCE, "А", "б" * 874)
    assert development_length({"reddit"}, Language.RU, _SOURCE) is None
    assert development_length(set(), Language.RU, _SOURCE) is None


@pytest.mark.parametrize(
    ("key", "maximum"),
    [("viber", 768), ("whatsapp", 1024), ("linkedin", 3000), ("x", 280), ("facebook", 63000)],
)
def test_only_enabled_photo_formats_count(key: str, maximum: int) -> None:
    length = development_length({key}, Language.RU, _SOURCE)
    assert length and length.minimum == maximum // 2 and length.maximum == maximum


async def test_development_caption_preserves_the_full_text_and_shortens_only_for_viber() -> None:
    example = Path(__file__).parents[1] / "docs" / "development-news-example.md"
    header, original, compact, _ = example.read_text().split("\n## ")
    source = header.split("](", 1)[1].split(")", 1)[0]
    _, title, text = original.strip().split("**")
    _, short_title, short = compact.strip().split("**")
    text, short = text.strip(), short.strip()
    assert title == short_title and len(f"{title}\n\n{text}") == 821
    assert len(text.split("\n\n")) == len(short.split("\n\n")) == 4
    assert preserves_story_paragraphs(MaterialKind.DEVELOPMENT, text, short)
    assert preserves_story_paragraphs(MaterialKind.DEVELOPMENT, text, short.replace("\n", "\r\n"))
    combined = short.replace("\n\n", " ")
    assert not preserves_story_paragraphs(MaterialKind.DEVELOPMENT, text, combined)
    assert not preserves_story_paragraphs(MaterialKind.DEVELOPMENT, text, short + "\n\nИтог.")
    assert preserves_story_paragraphs(MaterialKind.OWN, text, combined)
    assert preserves_story_paragraphs(MaterialKind.EXTERNAL, text, combined)
    assert preserves_story_paragraphs(MaterialKind.DEVELOPMENT, "Прежняя новость.", combined)
    keys = ("telegram", "whatsapp", "viber")
    language = Language.RU
    length = development_length(set(keys), language, source)
    assert length
    length.check(language, source, title, text)
    image = DraftImageView(
        id=uuid4(), media_type="image/jpeg", size=1000, sha256="0" * 64, url="/image"
    )
    revision_id = uuid4()
    full = PublicationText(
        title=title,
        text=text,
        review_state=LanguageReviewState.PASSED,
        revision_id=revision_id,
        report_id=None,
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    targets, routes = [], {}
    for key in keys:
        dest = uuid4()
        url = f"https://{key}.test/ru"
        targets.append(
            Target(
                platform_id=uuid4(),
                platform_name=key,
                platform_version=1,
                destination_id=dest,
                language=language,
                url=url,
                revision_id=revision_id,
                report_id=None,
            )
        )
        routes[dest] = ControlRoute(
            id=uuid4(),
            destination_id=dest,
            destination_url=url,
            language=language,
            adapter_key=key,
            credential_ref="test",
        )
    draft = Draft(id=uuid4(), kind=MaterialKind.DEVELOPMENT, tags=[])
    origin = PublicationSource(url=source, attribution=None)
    items = await destination_texts(
        session, draft, targets, routes, {language: full}, image, origin
    )
    assert [item.state for item in items] == ["fits", "fits", "over_limit"]
    assert all(item.text == text and item.title == title for item in items)
    assert [item.maximum for item in items] == [1024, 1024, 768]
    assert all(item.rendered.endswith(source + "\n\nDevelopment") for item in items)
    assert [item.used for item in items] == [963, 965, 965]
    session.get.assert_awaited_once()
    saved = PublicationVariant(title=short_title, text=short)
    session.get.return_value = saved
    proposed = await destination_texts(
        session, draft, targets, routes, {language: full}, image, origin
    )
    assert proposed[:2] == items[:2]
    assert proposed[2].state == "proposed" and proposed[2].used == 688
    saved.approved_by = uuid4()
    approved = await destination_texts(
        session, draft, targets, routes, {language: full}, image, origin
    )
    assert approved[:2] == items[:2]
    assert approved[2].state == "approved" and approved[2].text == short
