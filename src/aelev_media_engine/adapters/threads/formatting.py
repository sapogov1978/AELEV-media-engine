import re
from collections.abc import Sequence
from unicodedata import normalize

import emoji

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest

TEXT_LIMIT = PublicationTextLimit("text", 500, "weighted")
type ThreadsRequest = ControlDeliveryRequest | AutomaticDeliveryRequest
_INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _format(
    title: str | None,
    text: str,
    source_url: str | None = None,
    tags: Sequence[str] = (),
) -> PublishedTextFormat:
    parts = [part.strip() for part in (title, text, source_url) if part and part.strip()]
    rendered = normalize("NFC", append_publication_tags("\n\n".join(parts), tags))
    if not text.strip() or _INVALID.search(rendered):
        raise ValueError("Проверьте текст поста Threads")
    used = len(rendered)
    for item in emoji.emoji_list(rendered):
        glyph = item["emoji"]
        used += len(glyph.encode("utf-8")) - len(glyph)
    return PublishedTextFormat(rendered, used, TEXT_LIMIT.maximum, TEXT_LIMIT.unit)


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для публикации в Threads выберите ссылку на источник")
    tags = tuple(
        dict.fromkeys((*request.tags, *((request.editorial_tag,) if request.editorial_tag else ())))
    )
    return _format(request.title, request.text, request.source_url, tags)


def _within_limit(result: PublishedTextFormat) -> str:
    if result.used > result.maximum:
        raise ValueError(f"Текст Threads занимает {result.used} единиц при лимите {result.maximum}")
    return result.text


def validate_control_text(title: str | None, text: str) -> str:
    return _within_limit(_format(title, text))


def publication_text(request: ThreadsRequest) -> str:
    if isinstance(request, AutomaticDeliveryRequest):
        return _within_limit(preview_format(request))
    return validate_control_text(request.title, request.text)
