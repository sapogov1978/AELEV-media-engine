from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from aelev_media_engine.adapters.telegram import post as telegram_post
from aelev_media_engine.adapters.telegram.post import TelegramPublicPost, read_telegram_post
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

_URL = "https://t.me/aelev_news/42"
_EMBED = f"{_URL}?embed=1"
_DATE = "2026-12-04T10:05:09+01:00"


def _widget(
    text: str = "Post",
    *,
    data_post: str = "aelev_news/42",
    data_post_id: str = "42",
    date: str = _DATE,
    permalink: str = _URL,
    additional: str = "",
    views: str = "",
) -> str:
    return f"""
<div class="tgme_widget_message js-widget_message" data-post="{data_post}"
     data-post-id="{data_post_id}">
  <div class="tgme_widget_message_user"><img src="/avatar"></div>
  <div class="tgme_widget_message_bubble">
    <i class="tgme_widget_message_bubble_tail"><svg><path stroke="black"/></svg></i>
    <div class="tgme_widget_message_author"><a href="/aelev_news">Channel title</a></div>
    <div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>
    {additional}
    <div class="tgme_widget_message_footer js-message_footer">
      {views}
      <span><a class="tgme_widget_message_date" href="{permalink}"><time datetime="{date}"
         >4 дек.</time></a></span>
    </div>
  </div>
</div>
"""


def _reply(body: str, *, url: str = _EMBED, code: int = 200) -> ExternalResponse:
    return ExternalResponse(code, "text/html", {}, body.encode(), url)


async def test_reads_exact_widget_text_without_fetching_embedded_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _reply(
        _widget(
            "Тест &amp; карта<br><br/>  "
            '<a href="https://public.example/?a=1&amp;b=2" target="_blank" rel="noopener">'
            "https://public.example/?a=1&amp;b=2</a> и "
            '<a href="https://t.me/Aelev_News">@Aelev_News</a> '
            '<i class="emoji" style="background-image:url('
            "'//telegram.org/img/emoji/40/F09F8E89.png')\">"
            "<b>🎉</b></i>"
        )
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(telegram_post, "request_external", request)

    post = await read_telegram_post("Aelev_News", 42)

    assert post == TelegramPublicPost(
        "Тест & карта\n\n  https://public.example/?a=1&b=2 и @Aelev_News 🎉",
        datetime(2026, 12, 4, 9, 5, 9, tzinfo=UTC),
    )
    request.assert_awaited_once_with(
        CredentialScope("telegram", "@aelev_news", "read"),
        _EMBED,
        allowed_origins=("https://t.me",),
        allowed_content_types=("text/html",),
        max_body_bytes=128 * 1024,
        timeout_seconds=5,
        max_redirects=0,
    )


async def test_reads_photo_caption_with_link_in_the_expected_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photo = (
        f'<a class="tgme_widget_message_photo_wrap" href="{_URL}">'
        '<div class="tgme_widget_message_photo"></div></a>'
    )
    html = _widget(
        "<b>Заголовок &amp; план</b><br><br>Подпись<br><br>"
        '<a href="https://public.example/">https://public.example/</a>',
        additional=photo,
    )
    request = AsyncMock(
        side_effect=[_reply(html), _reply(html.replace(f'href="{_URL}"', 'href="/wrong"'))]
    )
    monkeypatch.setattr(telegram_post, "request_external", request)
    post = await read_telegram_post("aelev_news", 42)
    assert post == TelegramPublicPost(
        "Заголовок & план\n\nПодпись\n\nhttps://public.example/",
        datetime(2026, 12, 4, 9, 5, 9, tzinfo=UTC),
        has_photo=True,
        bold_title="Заголовок & план",
    )
    assert await read_telegram_post("aelev_news", 42) is None


@pytest.mark.parametrize(
    ("counter", "value", "rounded"),
    [("0", 0, False), ("1.2K", 1200, True), ("<i>9</i>42", None, False)],
)
async def test_reads_views_from_the_confirmed_widgets_footer(
    monkeypatch: pytest.MonkeyPatch, counter: str, value: int | None, rounded: bool
) -> None:
    html = _widget(
        views=(
            '<div class="tgme_widget_message_info">'
            f'<span class="tgme_widget_message_views">{counter}</span>'
            "</div>"
        )
    )
    monkeypatch.setattr(telegram_post, "request_external", AsyncMock(return_value=_reply(html)))
    post = await read_telegram_post("aelev_news", 42)
    assert post is not None
    assert (post.views, post.views_rounded) == (value, rounded)


@pytest.mark.parametrize(
    "html",
    [
        "<main>Join channel</main>",
        _widget(data_post="other_channel/42"),
        _widget(data_post="aelev_news/41"),
        _widget(data_post_id="41"),
        _widget(permalink=f"{_URL}?single"),
        _widget(date="2026-12-04T10:05:09"),
        _widget() + _widget(),
        _widget().replace("</div>\n", "", 1),
        _widget().replace('data-post-id="42"', 'data-post="aelev_news/41" data-post-id="42"'),
        _widget().replace("4 дек.</time>", "4 дек.</time><time datetime='2026-12-04T09:00:00Z'/>"),
        _widget().replace("</div>\n    ", "</div>\n    <span>extra text</span>"),
        _widget(additional='<div class="tgme_widget_message_reply">Quoted post</div>'),
        _widget(additional='<div class="tgme_widget_message_forwarded_from">Different site</div>'),
        _widget(additional='<a class="tgme_widget_message_photo_wrap">Caption</a>'),
        _widget(additional='<a class="tgme_widget_message_link_preview">Link preview</a>'),
        _widget("<b>Formatted</b>"),
        _widget("Подпись <b>внутри строки</b>"),
        _widget('<b><a href="https://other.example">https://public.example</a></b><br><br>Текст'),
        _widget("<tg-emoji emoji-id='42'>😀</tg-emoji>"),
        _widget('<a href="https://other.example">https://public.example</a>'),
        _widget('<a href="https://public.example" title="tooltip">https://public.example</a>'),
        _widget('<a href="https://public.example" href="https://other.example">public.example</a>'),
        _widget('<img src="/photo">Caption'),
        _widget(
            '<i class="emoji" style="background-image:url('
            "'//telegram.org/img/emoji/40/F09F9880.png')\">"
            "<b>🎉</b></i>"
        ),
    ],
)
async def test_rejects_ambiguous_or_unsupported_widget(
    monkeypatch: pytest.MonkeyPatch, html: str
) -> None:
    monkeypatch.setattr(telegram_post, "request_external", AsyncMock(return_value=_reply(html)))
    assert await read_telegram_post("aelev_news", 42) is None


@pytest.mark.parametrize(
    ("username", "identifier"),
    [("t.me/valid", 1), ("aelev_news?foo", 1), ("aelev_news", 0), ("aelev_news", 2**31)],
)
async def test_invalid_identity_never_fetches_a_widget(
    monkeypatch: pytest.MonkeyPatch, username: str, identifier: int
) -> None:
    request = AsyncMock()
    monkeypatch.setattr(telegram_post, "request_external", request)
    assert await read_telegram_post(username, identifier) is None
    request.assert_not_awaited()


@pytest.mark.parametrize(
    "response",
    [_reply(_widget(), code=429), _reply(_widget(), url=_URL), ExternalRequestError("timeout")],
)
async def test_missing_widget_is_unknown(
    monkeypatch: pytest.MonkeyPatch, response: ExternalResponse | ExternalRequestError
) -> None:
    request = (
        AsyncMock(side_effect=response)
        if isinstance(response, ExternalRequestError)
        else AsyncMock(return_value=response)
    )
    monkeypatch.setattr(telegram_post, "request_external", request)
    assert await read_telegram_post("aelev_news", 42) is None
