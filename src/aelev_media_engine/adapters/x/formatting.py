import re
from collections.abc import Sequence
from string import punctuation
from unicodedata import normalize

import emoji
from twitter_text import extract_urls_with_indices  # type: ignore[import-untyped]

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

TEXT_LIMIT = PublicationTextLimit("text", 280, "weighted")


# X twitter-text v3 assigns weight one to these four Unicode ranges.
_DOUBLE_WEIGHT = re.compile(r"[^\u0000-\u10ff\u2000-\u200d\u2010-\u201f\u2032-\u2037]")
_INVALID = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff\ufeff\ufffe\uffff]")
_CASHTAG = re.compile(
    r"(?<!\S)\$[A-Za-z]{1,6}(?:[._][A-Za-z]{1,2})?(?=$|[\s" + re.escape(punctuation) + "])"
)


def _prose_weight(text: str) -> int:
    # A joined emoji, including modern skin-tone sequences, is one weight-two entity.
    measured = emoji.replace_emoji(text, replace="界")
    return len(measured) + len(_DOUBLE_WEIGHT.findall(measured))


def _weighted_length(text: str) -> int:
    used = 0
    offset = 0
    for entity in extract_urls_with_indices(text):
        start, end = entity["indices"]
        used += _prose_weight(text[offset:start]) + 23
        offset = end
    return used + _prose_weight(text[offset:])


def _measure(
    title: str | None,
    text: str,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: Sequence[str] = (),
) -> PublishedTextFormat:
    if not text.strip():
        raise ValueError("Введите текст поста для X")
    fields = (title, text, source_url, editorial_tag)
    rendered = append_publication_tags("\n\n".join(part for part in fields if part), tags)
    rendered = normalize("NFC", rendered)
    if _INVALID.search(rendered) or rendered != rendered.strip():
        raise ValueError("Проверьте пробелы и управляющие символы в тексте X")
    if len(_CASHTAG.findall(rendered)) > 1:
        raise ValueError("Стандартный доступ X разрешает один тикер с символом $ на пост")
    return PublishedTextFormat(
        rendered, _weighted_length(rendered), TEXT_LIMIT.maximum, TEXT_LIMIT.unit
    )


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста в X нужна ссылка на источник")
    return _measure(
        request.title, request.text, request.source_url, request.editorial_tag, request.tags
    )


def render_x_text(
    title: str | None,
    text: str,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: Sequence[str] = (),
) -> str:
    result = _measure(title, text, source_url, editorial_tag, tags)
    if result.used > result.maximum:
        raise ValueError(f"Пост X занимает {result.used} единиц при лимите {result.maximum}")
    return result.text


def validate_control_text(title: str | None, text: str) -> str:
    return render_x_text(title, text)
