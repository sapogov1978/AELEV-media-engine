import re
from unicodedata import normalize
from urllib.parse import urlsplit

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

TITLE_LIMIT = PublicationTextLimit("title", 300, "code_points")
TEXT_LIMIT = PublicationTextLimit("text", 40_000, "code_points")
_INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _parts(title: str | None, body: str) -> tuple[str, str]:
    rendered_title = normalize("NFC", (title or "").strip())
    rendered_body = normalize("NFC", body.replace("\r\n", "\n"))
    if len(rendered_title.splitlines()) != 1 or "\t" in rendered_title:
        raise ValueError("Укажите заголовок поста Reddit в одной строке")
    if not rendered_body.strip():
        raise ValueError("Введите текст поста для Reddit")
    if _INVALID.search(rendered_title) or _INVALID.search(rendered_body):
        raise ValueError("Проверьте управляющие символы в посте Reddit")
    return rendered_title, rendered_body


def _source_link(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or any(character.isspace() or character in "<>" for character in value)
    ):
        raise ValueError("Укажите корректную ссылку на источник для Reddit")
    return f"<{value}>"


def _publication(request: AutomaticDeliveryRequest) -> tuple[str, str]:
    if request.source_attribution == "forward":
        raise ValueError("Для поста Reddit укажите ссылку на источник")
    if request.image is not None:
        raise ValueError("Редакционный адаптер Reddit принимает текстовые посты")
    if not request.text.strip():
        raise ValueError("Введите текст поста для Reddit")
    source = _source_link(request.source_url) if request.source_url else None
    parts = (request.text, source, request.editorial_tag)
    body = append_publication_tags("\n\n".join(value for value in parts if value), request.tags)
    return _parts(request.title, body)


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    title, body = _publication(request)
    value, limit = (title, TITLE_LIMIT) if len(title) > TITLE_LIMIT.maximum else (body, TEXT_LIMIT)
    return PublishedTextFormat(f"{title}\n\n{body}", len(value), limit.maximum, limit.unit)


def _limit(title: str, body: str) -> tuple[str, str]:
    if len(title) > TITLE_LIMIT.maximum:
        raise ValueError(f"Заголовок Reddit содержит более {TITLE_LIMIT.maximum} символов")
    if len(body) > TEXT_LIMIT.maximum:
        raise ValueError(f"Текст поста Reddit содержит более {TEXT_LIMIT.maximum} символов")
    return title, body


def render_publication(request: AutomaticDeliveryRequest) -> tuple[str, str]:
    return _limit(*_publication(request))


def render_control(title: str | None, text: str) -> tuple[str, str]:
    return _limit(*_parts(title, text))


def validate_control(title: str | None, text: str) -> str:
    rendered_title, body = render_control(title, text)
    return f"{rendered_title}\n\n{body}"
