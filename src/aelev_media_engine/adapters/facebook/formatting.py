import re
from unicodedata import normalize

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

# Предельная длина адаптера для поля message и подписи к фото.
TEXT_LIMIT = PublicationTextLimit("text", 63_000, "code_points")
CAPTION_LIMIT = PublicationTextLimit("caption", 63_000, "code_points")
_INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _measure(text: str, limit: PublicationTextLimit) -> PublishedTextFormat:
    rendered = normalize("NFC", text.replace("\r\n", "\n"))
    if not rendered.strip():
        raise ValueError("Введите текст поста для Facebook")
    if _INVALID.search(rendered):
        raise ValueError("Проверьте управляющие символы в тексте Facebook")
    return PublishedTextFormat(rendered, len(rendered), limit.maximum, limit.unit)


def _check_maximum(result: PublishedTextFormat) -> str:
    if result.used > result.maximum:
        raise ValueError(
            f"Пост Facebook содержит {result.used} символов при лимите {result.maximum}"
        )
    return result.text


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста Facebook нужна ссылка на источник")
    if not request.text.strip():
        raise ValueError("Введите текст поста для Facebook")
    fields = (request.title, request.text, request.source_url, request.editorial_tag)
    rendered = append_publication_tags("\n\n".join(part for part in fields if part), request.tags)
    limit = CAPTION_LIMIT if request.image is not None else TEXT_LIMIT
    return _measure(rendered, limit)


def render_publication(request: AutomaticDeliveryRequest) -> str:
    return _check_maximum(preview_format(request))


def validate_control(title: str | None, text: str) -> str:
    if not text.strip():
        raise ValueError("Введите текст поста для Facebook")
    rendered = "\n\n".join(part for part in (title, text) if part)
    return _check_maximum(_measure(rendered, TEXT_LIMIT))
