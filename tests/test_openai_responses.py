import asyncio
import json
import logging
import ssl
from collections.abc import Iterable
from datetime import UTC, datetime

import httpcore
import pytest
from pydantic import SecretStr

from aelev_media_engine.ai.responses import (
    OpenAIResponses,
    ReasoningEffort,
    ResponsesError,
    ResponsesResult,
)

_KEY = "fixture-openai-key"
_MODEL = "gpt-fixture"
_SECRET_HEADER = "provider-private-header"
_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


class _Stream(httpcore.AsyncMockStream):
    def __init__(self, response: bytes) -> None:
        super().__init__([response])
        self.sent = bytearray()
        self.tls_hostname: str | None = None
        self.tls_context: ssl.SSLContext | None = None

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.sent.extend(buffer)

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_hostname = server_hostname
        self.tls_context = ssl_context
        return self


class _Wire(httpcore.AsyncMockBackend):
    def __init__(self, response: bytes) -> None:
        super().__init__([])
        self.response = response
        self.dials: list[tuple[str, int]] = []
        self.streams: list[_Stream] = []
        self.error: httpcore.ConnectTimeout | None = None

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.dials.append((host, port))
        if self.error is not None:
            raise self.error
        stream = _Stream(self.response)
        self.streams.append(stream)
        return stream


def _http(status: int, body: bytes, *headers: bytes) -> bytes:
    return b"\r\n".join(
        (
            f"HTTP/1.1 {status} Fixture".encode(),
            b"Content-Type: application/json",
            b"Connection: close",
            f"Content-Length: {len(body)}".encode(),
            *headers,
            b"",
            body,
        ),
    )


def _content(text: str, annotations: list[dict[str, str]] | None = None) -> dict[str, object]:
    return {"type": "output_text", "text": text, "annotations": annotations or []}


def _message(*content: dict[str, object]) -> dict[str, object]:
    return {"type": "message", "role": "assistant", "status": "completed", "content": content}


def _completed(*output: dict[str, object]) -> dict[str, object]:
    return {
        "model": _MODEL + "-snapshot",
        "status": "completed",
        "usage": {"input_tokens": 71, "output_tokens": 23},
        "output": output or (_message(_content('{"text":"Заголовок"}')),),
    }


async def _call(
    wire: _Wire,
    *,
    web_search: bool = False,
    domains: tuple[str, ...] = (),
    output_limit: int = 160,
    model: str = _MODEL,
    reasoning_effort: ReasoningEffort | None = None,
    wait_for_result: bool = False,
) -> ResponsesResult:
    async with httpcore.AsyncConnectionPool(network_backend=wire, retries=0) as pool:
        return await OpenAIResponses(SecretStr(_KEY), transport=pool).request_structured(
            model=model,
            instructions="Сохраните смысл текста.",
            input_text="Редакторский текст",
            schema_name="translation_v1",
            schema=_SCHEMA,
            max_output_tokens=output_limit,
            web_search=web_search,
            allowed_domains=domains,
            reasoning_effort=reasoning_effort,
            wait_for_result=wait_for_result,
        )


async def test_fixed_tls_endpoint_and_structured_output(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    wire = _Wire(
        _http(200, json.dumps(_completed()).encode(), f"Set-Cookie: {_SECRET_HEADER}".encode())
    )
    result = await _call(wire)
    assert wire.dials == [("api.openai.com", 443)]
    assert result.model == _MODEL + "-snapshot"
    assert result.input_tokens == 71 and result.output_tokens == 23
    assert result.web_search_calls == 0 and not result.sources
    assert result.data == {"text": "Заголовок"}
    assert "Заголовок" not in repr(result)
    stream = wire.streams[0]
    assert stream.tls_hostname == "api.openai.com"
    assert stream.tls_context is not None and stream.tls_context.verify_mode == ssl.CERT_REQUIRED
    assert stream.tls_context.check_hostname
    raw_headers, _, body = bytes(stream.sent).partition(b"\r\n\r\n")
    assert raw_headers.startswith(b"POST /v1/responses HTTP/1.1\r\n")
    assert b"authorization: bearer " + _KEY.encode() in raw_headers.lower()
    assert json.loads(body) == {
        "model": _MODEL,
        "instructions": "Сохраните смысл текста.",
        "input": "Редакторский текст",
        "store": False,
        "max_output_tokens": 160,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "translation_v1",
                "schema": _SCHEMA,
                "strict": True,
            }
        },
    }
    assert _KEY not in caplog.text and _SECRET_HEADER not in caplog.text
    assert "Редакторский текст" not in caplog.text


async def test_default_client_ignores_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = _Wire(_http(200, json.dumps(_completed()).encode()))

    async def connect(
        _backend: httpcore.AnyIOBackend,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await wire.connect_tcp(host, port, timeout, local_address, socket_options)

    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.org")
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    result = await OpenAIResponses(SecretStr(_KEY)).request_structured(
        model=_MODEL,
        instructions="Translate.",
        input_text="Draft",
        schema_name="translation_v1",
        schema=_SCHEMA,
        max_output_tokens=100,
    )
    assert result.input_tokens == 71 and wire.dials == [("api.openai.com", 443)]


async def test_web_search_bounds_calls_and_keeps_attributed_https_sources() -> None:
    cited = "https://docs.example.org/brief"
    consulted = "https://example.org/briefings"
    response = _completed(
        {
            "type": "web_search_call",
            "status": "completed",
            "action": {
                "type": "search",
                "sources": [
                    {"type": "url", "url": consulted},
                    {"type": "url", "url": cited},
                    {"type": "url", "url": "https://example.org.other.test/lookalike"},
                ],
            },
        },
        {"type": "reasoning"},
        _message(
            _content(
                '{"text":"draft"}',
                [
                    {"type": "url_citation", "url": cited},
                    {"type": "url_citation", "url": "http://example.org/insecure"},
                    {"type": "not_a_citation", "url": "https://example.org/irrelevant"},
                ],
            )
        ),
    )
    wire = _Wire(_http(200, json.dumps(response).encode()))
    result = await _call(wire, web_search=True, domains=("EXAMPLE.ORG",), reasoning_effort="low")
    assert result.sources == (cited, consulted) and result.web_search_calls == 1
    assert cited not in repr(result)
    _, _, body = bytes(wire.streams[0].sent).partition(b"\r\n\r\n")
    request = json.loads(body)
    assert request["max_tool_calls"] == 1
    assert request["reasoning"] == {"effort": "low"}
    assert request["tools"] == [
        {
            "type": "web_search",
            "search_context_size": "low",
            "filters": {"allowed_domains": ["example.org"]},
        }
    ]
    assert request["include"] == ["web_search_call.action.sources"]


@pytest.mark.parametrize("billable", [0, 2])
async def test_reported_billable_operations_override_output_count(billable: int) -> None:
    tool: dict[str, object] = {"type": "web_search_call", "status": "completed"}
    message = _message(_content('{"text":"draft"}'))
    stats = {"tool_usage": {"web_search": {"num_requests": billable}}}
    wire = _Wire(_http(200, json.dumps(_completed(tool, message) | stats).encode()))
    result = await _call(wire, web_search=True)
    assert result.web_search_calls == billable

    excessive = _Wire(_http(200, json.dumps(_completed(tool, tool, message) | stats).encode()))
    with pytest.raises(ResponsesError, match="^invalid_response$") as error:
        await _call(excessive, web_search=True)
    assert error.value.web_search_calls == billable
    assert error.value.input_tokens == 71 and error.value.output_tokens == 23


@pytest.mark.parametrize("billable", [True, -1, 1.0, "1", None])
async def test_malformed_billable_operations_preserve_known_tokens(billable: object) -> None:
    document = _completed() | {"tool_usage": {"web_search": {"num_requests": billable}}}
    wire = _Wire(_http(200, json.dumps(document).encode()))
    with pytest.raises(ResponsesError, match="^invalid_usage$") as error:
        await _call(wire, web_search=True)
    assert error.value.may_be_billed and error.value.web_search_calls is None
    assert error.value.input_tokens == 71 and error.value.output_tokens == 23


@pytest.mark.parametrize(
    ("status", "code", "billable"),
    [
        (302, "upstream_error", True),
        (400, "request_rejected", False),
        (401, "request_rejected", False),
        (408, "upstream_error", True),
        (409, "upstream_error", True),
        (429, "rate_limited", False),
        (503, "upstream_error", True),
    ],
)
async def test_http_errors_have_safe_codes_and_one_attempt(
    status: int, code: str, billable: bool
) -> None:
    wire = _Wire(
        _http(
            status,
            b'{"error":{"message":"private text"}}',
            b"Location: https://other.example/endpoint",
            b"Retry-After: 30",
        )
    )
    with pytest.raises(ResponsesError) as error:
        await _call(wire)
    assert error.value.code == code and error.value.may_be_billed is billable
    assert str(error.value) == code and "private text" not in repr(error.value)
    assert wire.dials == [("api.openai.com", 443)]
    assert error.value.input_tokens is None and error.value.output_tokens is None
    if status == 429:
        assert error.value.retry_at is not None
        assert 0 < (error.value.retry_at - datetime.now(UTC)).total_seconds() <= 30


async def test_slow_generation_can_finish_without_changing_other_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _Stream.read

    async def delayed(self: _Stream, max_bytes: int, timeout: float | None = None) -> bytes:
        await asyncio.sleep(0.06)
        return await read(self, max_bytes, timeout)

    monkeypatch.setattr(_Stream, "read", delayed)
    monkeypatch.setattr("aelev_media_engine.ai.responses._TIMEOUT_SECONDS", 0.02)
    wire = _Wire(_http(200, json.dumps(_completed()).encode()))
    with pytest.raises(ResponsesError, match="^timeout$"):
        await _call(wire)
    result = await _call(wire, wait_for_result=True)
    assert result.data == {"text": "Заголовок"}
    assert len(wire.dials) == 2


async def test_quota_and_network_timeout_have_different_accounting() -> None:
    quota = _Wire(_http(429, b'{"error":{"code":"insufficient_quota","message":"private"}}'))
    with pytest.raises(ResponsesError, match="^quota_exhausted$") as error:
        await _call(quota)
    assert not error.value.may_be_billed
    unreachable = _Wire(b"")
    unreachable.error = httpcore.ConnectTimeout("private network details")
    with pytest.raises(ResponsesError, match="^timeout$") as error:
        await _call(unreachable)
    assert error.value.may_be_billed and error.value.retry_at is None
    assert unreachable.dials == [("api.openai.com", 443)]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"status": "incomplete"}, "incomplete"),
        ({"output": [_message({"type": "refusal", "refusal": "private"})]}, "refused"),
        ({"output": [_message(_content('{"a":1,"a":2}'))]}, "invalid_response"),
        ({"output": [_message(_content('{"a":NaN}'))]}, "invalid_response"),
        ({"output": [_message(_content('{"a":1e500}'))]}, "invalid_response"),
        ({"output": [_message(_content('["single"]'))]}, "invalid_response"),
        ({"output": [_message(_content("{}"), _content("{}"))]}, "invalid_response"),
    ],
)
async def test_unsuccessful_output_preserves_reported_usage(
    changes: dict[str, object], code: str
) -> None:
    wire = _Wire(_http(200, json.dumps(_completed() | changes).encode()))
    with pytest.raises(ResponsesError) as error:
        await _call(wire)
    assert error.value.code == code and error.value.may_be_billed
    assert error.value.input_tokens == 71 and error.value.output_tokens == 23
    assert error.value.web_search_calls == 0


async def test_completed_output_requires_tokens_and_bounded_body() -> None:
    missing_usage = _Wire(_http(200, json.dumps(_completed() | {"usage": None}).encode()))
    with pytest.raises(ResponsesError, match="^invalid_usage$") as error:
        await _call(missing_usage)
    assert error.value.may_be_billed and error.value.input_tokens is None
    oversized = _Wire(_http(200, b" " * (1024 * 1024 + 1)))
    with pytest.raises(ResponsesError, match="^invalid_response$"):
        await _call(oversized)


async def test_invalid_arguments_leave_network_unused() -> None:
    wire = _Wire(b"")
    with pytest.raises(ResponsesError, match="^invalid_request$") as error:
        await _call(wire, model="gpt-bad\r\n", output_limit=0)
    assert not error.value.may_be_billed
    with pytest.raises(ResponsesError, match="^invalid_request$"):
        await _call(wire, web_search=True, domains=("https://private.test",))
    with pytest.raises(ResponsesError, match="^invalid_request$"):
        await _call(wire, domains=("example.org",))
    assert not wire.dials


@pytest.mark.parametrize("level", ["none", "low", "medium", "high", "xhigh", "max"])
async def test_serializes_requested_reasoning_effort(level: ReasoningEffort) -> None:
    wire = _Wire(_http(200, json.dumps(_completed()).encode()))
    await _call(wire, model="gpt-6-luna", reasoning_effort=level)
    body = bytes(wire.streams[0].sent).partition(b"\r\n\r\n")[2]
    assert json.loads(body)["reasoning"] == {"effort": level}
