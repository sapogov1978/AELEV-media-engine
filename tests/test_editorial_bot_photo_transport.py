import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import BytesIO

import httpcore
import pytest
from PIL import Image
from pydantic import JsonValue, SecretStr

from aelev_media_engine.adapters.telegram.formatting import render_telegram_post
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto
from aelev_media_engine.editorial.images import MAX_IMAGE_BYTES
from aelev_media_engine.editorial_bot.menu import SECTIONS, configure_private_menu
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    acknowledge_callback,
    edit_private_card,
    read_telegram_photo,
    send_private_post_preview,
    send_private_preview,
)
from aelev_media_engine.security import egress

_TOKEN = SecretStr("1:" + "x" * 24)
_ORIGIN = "https://api.telegram.org"


def _response(result: object) -> httpcore.Response:
    return httpcore.Response(
        200,
        headers={"content-type": "application/json"},
        content=json.dumps({"ok": True, "result": result}).encode(),
    )


@pytest.fixture
def png() -> bytes:
    output = BytesIO()
    with Image.new("RGB", (8, 8), "gray") as image:
        image.save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def pinned_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[httpcore.Response], list[dict[str, object]]]:
    responses: list[httpcore.Response] = []
    requests: list[dict[str, object]] = []

    async def addresses(endpoint: egress._Endpoint) -> tuple[()]:
        assert endpoint.origin == _ORIGIN and _TOKEN.get_secret_value() not in endpoint.url
        return ()

    @asynccontextmanager
    async def exchange(
        _endpoint: egress._Endpoint, _addresses: tuple[object, ...], **request: object
    ) -> AsyncIterator[httpcore.Response]:
        assert egress._EXTERNAL_REQUEST.get()
        requests.append(request)
        yield responses.pop(0)

    monkeypatch.setattr(egress, "_addresses", addresses)
    monkeypatch.setattr(egress, "_pinned_exchange", exchange)
    return responses, requests


async def test_menu_publishes_and_verifies_sections_in_private_chats(
    pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]],
) -> None:
    responses, requests = pinned_responses
    commands = [
        {"command": name, "description": section.title} for name, section in SECTIONS.items()
    ]
    responses.extend([_response(True), _response(commands)])
    await configure_private_menu(_TOKEN, tuple(SECTIONS), chat_id=123)

    assert [str(request["url"]).rsplit("/", 1)[-1] for request in requests] == [
        "setMyCommands",
        "getMyCommands",
    ]
    bodies = []
    for request in requests:
        body = request["content"]
        assert isinstance(body, bytes)
        bodies.append(json.loads(body))
    scope = {"type": "chat", "chat_id": 123}
    assert bodies == [{"scope": scope, "commands": commands}, {"scope": scope}]


async def test_photo_download_requires_fixed_bot_api_and_valid_image(
    png: bytes, pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]]
) -> None:
    responses, requests = pinned_responses
    responses.extend(
        (
            _response({"file_path": "photos/file_4.png", "file_size": len(png)}),
            httpcore.Response(
                200, headers={"content-type": "application/octet-stream"}, content=png
            ),
        )
    )
    assert await read_telegram_photo(_TOKEN, "photo_4") == (png, "image/png")
    assert [item["method"] for item in requests] == ["POST", "GET"]
    token = _TOKEN.get_secret_value()
    assert [item["url"] for item in requests] == [
        f"{_ORIGIN}/bot{token}/getFile",
        f"{_ORIGIN}/file/bot{token}/photos/file_4.png",
    ]
    assert requests[0]["content"] == b'{"file_id": "photo_4"}'
    assert requests[1]["content"] is None
    assert not egress._EXTERNAL_REQUEST.get()


@pytest.mark.parametrize(
    "metadata",
    [
        {"file_path": "https://external.example/image.png"},
        {"file_path": "photos/../secret.png"},
        {"file_path": "photos/%2e%2e/secret.png"},
        {"file_path": "photos/file.png?param=secret"},
        {"file_path": "photos/file.png", "file_size": MAX_IMAGE_BYTES + 1},
    ],
)
async def test_invalid_metadata_cannot_trigger_a_download(
    metadata: dict[str, object],
    pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]],
) -> None:
    responses, requests = pinned_responses
    responses.append(_response(metadata))
    with pytest.raises(EditorialBotTransportError) as error:
        await read_telegram_photo(_TOKEN, "photo_4")
    assert _TOKEN.get_secret_value() not in str(error.value)
    assert str(metadata["file_path"]) not in str(error.value)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpcore.Response(302, headers={"location": "https://external.example/file"}),
        httpcore.Response(200, headers={"content-type": "image/png"}, content=b"invalid-image"),
        httpcore.Response(
            200, headers={"content-type": "image/png"}, content=b"x" * (MAX_IMAGE_BYTES + 1)
        ),
    ],
)
async def test_download_rejects_redirect_format_and_oversized_body(
    reply: httpcore.Response,
    pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]],
) -> None:
    responses, requests = pinned_responses
    responses.extend((_response({"file_path": "photos/file.png"}), reply))
    with pytest.raises(EditorialBotTransportError):
        await read_telegram_photo(_TOKEN, "photo_4")
    assert len(requests) == 2
    assert not egress._EXTERNAL_REQUEST.get()


async def test_private_preview_and_callback_ack_are_distinct_bot_api_calls(
    png: bytes, pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]]
) -> None:
    responses, requests = pinned_responses
    responses.extend(
        (
            _response({"message_id": 10, "chat": {"id": 9, "type": "private"}, "photo": [{}]}),
            _response(True),
        )
    )
    assert await send_private_preview(_TOKEN, 9, png, "image/png") == 10
    await acknowledge_callback(_TOKEN, "button-17")
    photo_request, button_request = requests
    assert str(photo_request["url"]).endswith("/sendPhoto")
    assert photo_request["method"] == button_request["method"] == "POST"
    body = photo_request["content"]
    assert isinstance(body, bytes)
    assert b'name="chat_id"\r\n\r\n9\r\n' in body
    assert b'name="photo"; filename="image.png"\r\nContent-Type: image/png\r\n\r\n' + png in body
    assert str(button_request["url"]).endswith("/answerCallbackQuery")
    assert button_request["content"] == b'{"callback_query_id": "button-17"}'


async def test_preview_rejects_channel_and_missing_private_photo_receipt(
    png: bytes, pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]]
) -> None:
    responses, requests = pinned_responses
    with pytest.raises(EditorialBotTransportError):
        await send_private_preview(_TOKEN, -9, png, "image/png")
    assert not requests
    responses.append(_response({"message_id": 9, "chat": {"id": 10, "type": "private"}}))
    with pytest.raises(EditorialBotTransportError):
        await send_private_preview(_TOKEN, 9, png, "image/png")
    assert len(requests) == 1


@pytest.mark.parametrize("has_photo", [False, True])
async def test_private_post_preview_uses_the_publication_payload(
    has_photo: bool,
    png: bytes,
    pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]],
) -> None:
    responses, requests = pinned_responses
    post = render_telegram_post(
        title="Рынок 📈",
        text="Текст <с параметрами> https://example.org/method?a=1&b=2",
        source_url="https://t.me/research/47",
        tags=("#Research", "#Validation"),
        has_photo=has_photo,
    )
    assert post is not None
    expected_text = (
        "Рынок 📈\n\nТекст <с параметрами> https://example.org/method?a=1&b=2"
        "\n\nhttps://t.me/research/47\n\n#Research #Validation"
    )
    expected_bold = [{"type": "bold", "offset": 0, "length": 8}]
    key = "caption" if has_photo else "text"
    entities_key = "caption_entities" if has_photo else "entities"
    response: dict[str, object] = {
        "message_id": 15,
        "chat": {"type": "private", "id": 9},
        key: expected_text,
        entities_key: expected_bold,
    }
    if has_photo:
        response["photo"] = [{}]
    responses.append(_response(response))
    photo = TelegramPhoto("image/png", png) if has_photo else None
    keyboard: JsonValue = {
        "inline_keyboard": [[{"text": "Согласовать", "callback_data": "review"}]]
    }
    assert (
        await send_private_post_preview(_TOKEN, 9, post, photo=photo, reply_markup=keyboard) == 15
    )
    [request] = requests
    body = request["content"]
    assert isinstance(body, bytes)
    if has_photo:
        assert str(request["url"]).endswith("/sendPhoto")
        assert b'name="caption"\r\n\r\n' + expected_text.encode() + b"\r\n" in body
        assert b'name="caption_entities"\r\n\r\n' + json.dumps(expected_bold).encode() in body
        assert b'name="reply_markup"\r\n\r\n' + json.dumps(keyboard).encode() in body
        assert (
            b'name="photo"; filename="image.png"\r\nContent-Type: image/png\r\n\r\n' + png in body
        )
    else:
        assert str(request["url"]).endswith("/sendMessage")
        assert json.loads(body) == {
            "chat_id": 9,
            "text": expected_text,
            "entities": expected_bold,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": keyboard,
        }


async def test_private_post_preview_checks_type_photo_and_bold_receipt(
    png: bytes, pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]]
) -> None:
    responses, requests = pinned_responses
    post = render_telegram_post(title="Заголовок", text="Содержание", has_photo=True)
    assert post is not None
    photo = TelegramPhoto("image/png", png)
    with pytest.raises(EditorialBotTransportError):
        await send_private_post_preview(_TOKEN, -9, post, photo=photo)
    with pytest.raises(EditorialBotTransportError):
        await send_private_post_preview(_TOKEN, 9, post)
    assert not requests

    responses.append(
        _response(
            {
                "message_id": 16,
                "chat": {"type": "private", "id": 9},
                "caption": post.text,
                "photo": [{}],
            }
        )
    )
    with pytest.raises(EditorialBotTransportError):
        await send_private_post_preview(_TOKEN, 9, post, photo=photo)
    assert len(requests) == 1


def test_photo_preview_and_text_have_the_same_utf16_limits_as_publication() -> None:
    assert render_telegram_post(title=None, text="📈" * 512, has_photo=True) is not None
    assert render_telegram_post(title=None, text="📈" * 513, has_photo=True) is None
    assert render_telegram_post(title=None, text="📈" * 2048) is not None
    assert render_telegram_post(title=None, text="📈" * 2049) is None


async def test_card_update_requires_a_private_message_and_matching_receipt(
    pinned_responses: tuple[list[httpcore.Response], list[dict[str, object]]],
) -> None:
    responses, requests = pinned_responses
    answer: dict[str, JsonValue] = {
        "method": "sendMessage",
        "chat_id": 9,
        "text": "Черновики",
        "reply_markup": {"inline_keyboard": [[{"text": "Назад", "callback_data": "back"}]]},
    }
    with pytest.raises(EditorialBotTransportError):
        await edit_private_card(_TOKEN, -9, 10, answer)
    with pytest.raises(EditorialBotTransportError):
        await edit_private_card(_TOKEN, 9, 0, answer)
    with pytest.raises(EditorialBotTransportError):
        await edit_private_card(_TOKEN, 9, 10, {**answer, "reply_markup": {"force_reply": True}})
    assert not requests

    responses.extend(
        (
            _response({"message_id": 10, "chat": {"id": 9, "type": "private"}}),
            _response({"message_id": 10, "chat": {"id": 9, "type": "channel"}}),
        )
    )
    await edit_private_card(_TOKEN, 9, 10, answer)
    request = requests[0]
    payload = request["content"]
    assert isinstance(payload, bytes)
    assert str(request["url"]).endswith("/editMessageText")
    assert json.loads(payload) == {
        "chat_id": 9,
        "message_id": 10,
        "text": "Черновики",
        "reply_markup": answer["reply_markup"],
    }
    with pytest.raises(EditorialBotTransportError):
        await edit_private_card(_TOKEN, 9, 10, answer)
