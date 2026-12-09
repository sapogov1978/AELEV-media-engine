from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.editorial.service import MAX_DRAFT_TEXT
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

# Whapi.Cloud не указывает пределы для текста и подписи в канале. Применяем предел редакции.
_TEXT_LIMIT = PublicationTextLimit("text", MAX_DRAFT_TEXT, "code_points")
_CAPTION_LIMIT = PublicationTextLimit("caption", MAX_DRAFT_TEXT, "code_points")
TEXT_LIMITS = (_TEXT_LIMIT, _CAPTION_LIMIT)


def _measure(
    title: str | None,
    text: str,
    limit: PublicationTextLimit,
    *,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: tuple[str, ...] = (),
) -> PublishedTextFormat:
    if not text.strip():
        raise ValueError("Введите текст поста для WhatsApp")
    heading = f"*{title}*" if title else None
    parts = (heading, text, source_url, editorial_tag)
    rendered = append_publication_tags("\n\n".join(part for part in parts if part), tags)
    if "\x00" in rendered or rendered.startswith("\ufeff"):
        raise ValueError("Проверьте управляющие символы в посте WhatsApp")
    try:
        rendered.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Проверьте символы поста WhatsApp") from None
    return PublishedTextFormat(rendered, len(rendered), limit.maximum, limit.unit)


def format_publication(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста в WhatsApp нужна ссылка на источник")
    return _measure(
        request.title,
        request.text,
        _CAPTION_LIMIT if request.image else _TEXT_LIMIT,
        source_url=request.source_url,
        editorial_tag=request.editorial_tag,
        tags=request.tags,
    )


def validate_control(title: str | None, text: str) -> str:
    result = _measure(title, text, _TEXT_LIMIT)
    if result.used > result.maximum:
        raise ValueError(f"Сократите контрольный пост до {result.maximum} символов")
    return result.text
