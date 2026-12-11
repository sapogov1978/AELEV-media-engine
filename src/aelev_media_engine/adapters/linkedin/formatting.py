import re
from unicodedata import normalize

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

TEXT_LIMIT = PublicationTextLimit("text", 3_000, "utf16_units")
_INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")
_LITTLE_RESERVED = re.compile(r"(?<!\S)#\w+|[|{}@\[\]()<>#\\*_~]")
_HASHTAG_TEMPLATE = re.compile(r"(?<!\\)\{hashtag\|\\?#\|((?:\w|\\_)+)\}")


def _plain(text: str) -> str:
    return normalize("NFC", text.replace("\r\n", "\n"))


def encode_commentary(text: str) -> str:
    """Экранировать обычный текст и сохранить отдельные хештеги."""
    return _LITTLE_RESERVED.sub(
        lambda match: (
            match[0] if match[0].startswith("#") and len(match[0]) > 1 else "\\" + match[0]
        ),
        _plain(text),
    )


def commentary_matches(actual: object, expected: str) -> bool:
    if not isinstance(actual, str):
        return False
    # Posts API возвращает хештеги в полной записи little.
    return (
        _HASHTAG_TEMPLATE.sub(lambda match: "#" + match[1].replace(r"\_", "_"), _plain(actual))
        == expected
    )


def _measure(text: str) -> PublishedTextFormat:
    plain = _plain(text)
    if not plain.strip():
        raise ValueError("Введите текст поста для LinkedIn")
    if _INVALID.search(plain):
        raise ValueError("Удалите управляющие символы из текста LinkedIn")
    used = len(encode_commentary(plain).encode("utf-16-le")) // 2
    return PublishedTextFormat(plain, used, TEXT_LIMIT.maximum, TEXT_LIMIT.unit)


def _accepted_text(result: PublishedTextFormat) -> str:
    if result.used > result.maximum:
        raise ValueError(f"Длина текста LinkedIn — {result.used} при пределе {result.maximum}")
    return result.text


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста LinkedIn нужна ссылка на источник")
    if not request.text.strip():
        raise ValueError("Введите текст поста для LinkedIn")
    fields = (request.title, request.text, request.source_url, request.editorial_tag)
    text = append_publication_tags("\n\n".join(part for part in fields if part), request.tags)
    return _measure(text)


def render_publication(request: AutomaticDeliveryRequest) -> str:
    return _accepted_text(preview_format(request))


def validate_control(title: str | None, text: str) -> str:
    if not text.strip():
        raise ValueError("Введите текст поста для LinkedIn")
    return _accepted_text(_measure("\n\n".join(part for part in (title, text) if part)))
