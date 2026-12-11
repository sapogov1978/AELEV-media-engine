import re
from unicodedata import normalize

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

# Консервативные пределы адаптера до проверки границ в канале.
TEXT_LIMIT = PublicationTextLimit("text", 4096, "utf16_units")
CAPTION_LIMIT = PublicationTextLimit("caption", 1024, "utf16_units")
_INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _title(value: str | None) -> str | None:
    if not value:
        return None
    if "\r" in value or "\n" in value or "*" in value:
        raise ValueError("Укажите заголовок WhatsApp в одной строке без звёздочек")
    return f"*{value.strip()}*" if value.strip() else None


def _measure(text: str, limit: PublicationTextLimit) -> PublishedTextFormat:
    rendered = normalize("NFC", text.replace("\r\n", "\n"))
    if _INVALID.search(rendered):
        raise ValueError("Проверьте управляющие символы в тексте WhatsApp")
    return PublishedTextFormat(
        rendered, len(rendered.encode("utf-16-le")) // 2, limit.maximum, limit.unit
    )


def _within_limit(result: PublishedTextFormat) -> str:
    if result.used > result.maximum:
        raise ValueError(f"Текст WhatsApp занимает {result.used} из {result.maximum} единиц UTF-16")
    return result.text


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста WhatsApp укажите ссылку на источник")
    if not request.text.strip():
        raise ValueError("Введите текст поста для WhatsApp")
    parts = (_title(request.title), request.text, request.source_url, request.editorial_tag)
    text = append_publication_tags("\n\n".join(part for part in parts if part), request.tags)
    return _measure(text, CAPTION_LIMIT if request.image is not None else TEXT_LIMIT)


def render_publication(request: AutomaticDeliveryRequest) -> str:
    return _within_limit(preview_format(request))


def validate_control(title: str | None, text: str) -> str:
    if not text.strip():
        raise ValueError("Введите текст поста для WhatsApp")
    rendered = "\n\n".join(part for part in (_title(title), text) if part)
    return _within_limit(_measure(rendered, TEXT_LIMIT))
