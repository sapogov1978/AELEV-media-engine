from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import LanguageReviewState
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.schemas import PublicationSource, PublicationText, Target
from aelev_media_engine.publication.variants import destination_texts, protected_links


def test_shortening_preserves_article_url_with_parentheses() -> None:
    link = "https://example.org/research_(markets)?revision=3"
    assert protected_links(f"Источник ({link}).") == {link}
    assert protected_links("Обзор (https://example.org/topic_(markets)).") == {
        "https://example.org/topic_(markets)"
    }


@pytest.mark.parametrize(
    ("body", "x_state"),
    [
        ("На длинной дистанции результат сохраняется. " * 10, "over_limit"),
        ("Тикеры $AAPL и $MSFT", "invalid"),
        (" ".join(f"https://example.org/article/{i}" for i in range(14)), "invalid"),
    ],
)
async def test_one_material_keeps_its_full_copy_for_larger_destination(
    body: str, x_state: str
) -> None:
    language = Language("ru")
    draft = Draft(id=uuid4(), kind=MaterialKind.OWN, tags=["#Research", "#Validation"])
    revision_id = uuid4()
    full = PublicationText(
        title="Результат",
        text=body.strip(),
        review_state=LanguageReviewState.PASSED,
        revision_id=revision_id,
        report_id=None,
    )
    targets, routes = [], {}
    for key, url in (("telegram", "https://t.me/example"), ("x", "https://x.com/example")):
        target = Target(
            platform_id=uuid4(),
            platform_name=key,
            platform_version=1,
            destination_id=uuid4(),
            language=language,
            url=url,
            revision_id=revision_id,
            report_id=None,
        )
        targets.append(target)
        routes[target.destination_id] = ControlRoute(
            id=uuid4(),
            destination_id=target.destination_id,
            destination_url=url,
            language=language,
            adapter_key=key,
            credential_ref="test",
        )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    source = PublicationSource(url="https://example.org/original", attribution="link")
    telegram, x = await destination_texts(
        session,
        draft,
        targets,
        routes,
        {language: full},
        image=None,
        source=source,
    )
    assert telegram.state == "fits"
    assert telegram.text == x.text == full.text
    assert telegram.rendered.endswith("https://example.org/original\n\n#Research #Validation")
    assert x.state == x_state and x.fingerprint != telegram.fingerprint
    if x_state == "over_limit":
        assert x.maximum == 280 and x.used > x.maximum
    else:
        assert x.reason
    draft.tags = ["#Validation", "#Engineering"]
    _, updated = await destination_texts(
        session,
        draft,
        targets,
        routes,
        {language: full},
        image=None,
        source=source,
    )
    if x_state == "over_limit":
        assert x.fingerprint != updated.fingerprint
