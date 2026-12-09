from dataclasses import replace
from uuid import uuid4

import pytest

from aelev_media_engine.adapters.whatsapp.formatting import (
    TEXT_LIMITS,
    format_publication,
    validate_control,
)
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.service import MAX_DRAFT_TEXT
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest


@pytest.fixture
def request_for_channel() -> AutomaticDeliveryRequest:
    return AutomaticDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_id=uuid4(),
        destination_url="https://whatsapp.com/channel/AbCdEfGhIjKlMnOpQrStUvWx",
        language=Language("ru"),
        credential_ref="fixture",
        title="Новый инструмент",
        text="Данные готовы 👩🏽‍💻",
        source_url="https://example.org/article",
        source_attribution="link",
        tags=("#Research", "#Validation"),
    )


@pytest.mark.parametrize("photo", [False, True], ids=["text", "caption"])
def test_formats_agreed_channel_post(
    request_for_channel: AutomaticDeliveryRequest, photo: bool
) -> None:
    image = (
        DraftImageView(id=uuid4(), media_type="image/png", size=10, sha256="a" * 64, url="/image")
        if photo
        else None
    )
    result = format_publication(replace(request_for_channel, image=image))
    assert result.text == (
        "*Новый инструмент*\n\nДанные готовы 👩🏽‍💻\n\nhttps://example.org/article"
        "\n\n#Research #Validation"
    )
    assert result.used == len(result.text) and result.unit == "code_points"
    assert result.maximum == MAX_DRAFT_TEXT


def test_uses_editorial_length_for_complete_rendered_text(
    request_for_channel: AutomaticDeliveryRequest,
) -> None:
    assert {rule.field for rule in TEXT_LIMITS} == {"text", "caption"}
    limit = MAX_DRAFT_TEXT
    sample = replace(request_for_channel, title=None, source_url=None, tags=(), text="🌟" * limit)
    assert validate_control(None, sample.text) == sample.text
    measured = format_publication(replace(sample, editorial_tag="#Development"))
    assert measured.used > measured.maximum
    assert measured.text.endswith("\n\n#Development")
    with pytest.raises(ValueError, match="Сократите"):
        validate_control("Заголовок", sample.text)


def test_rejects_native_forward_and_invalid_text(
    request_for_channel: AutomaticDeliveryRequest,
) -> None:
    with pytest.raises(ValueError, match="ссылка"):
        format_publication(replace(request_for_channel, source_attribution="forward"))
    for text in ("   ", "abc\x00", "\ud800", "\ufeffabc"):
        with pytest.raises(ValueError):
            validate_control(None, text)
