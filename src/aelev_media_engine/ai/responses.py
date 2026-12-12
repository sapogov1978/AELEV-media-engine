import asyncio
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Literal
from urllib.parse import urlsplit

import httpcore
from pydantic import SecretStr

from aelev_media_engine.security.egress import _EXTERNAL_REQUEST
from aelev_media_engine.source_adapters.contracts import SourceAdapterError, https_url

_ENDPOINT = "https://api.openai.com/v1/responses"
_TIMEOUT_SECONDS = 18.0
_MAX_REQUEST_BYTES = 1_048_576
_MAX_RESPONSE_BYTES = 1_048_576
_MAX_ERROR_BYTES = 16_384
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_SCHEMA_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

type ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = ("none", "low", "medium", "high", "xhigh", "max")

type ErrorCode = Literal[
    "invalid_request",
    "request_rejected",
    "timeout",
    "network_error",
    "upstream_error",
    "rate_limited",
    "quota_exhausted",
    "invalid_response",
    "invalid_usage",
    "refused",
    "incomplete",
]


class ResponsesError(RuntimeError):
    def __init__(
        self,
        code: ErrorCode,
        *,
        may_be_billed: bool = True,
        retry_at: datetime | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        web_search_calls: int | None = None,
    ) -> None:
        self.code = code
        self.may_be_billed = may_be_billed
        self.retry_at = retry_at
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.web_search_calls = web_search_calls
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ResponsesResult:
    model: str
    data: dict[str, object] = field(repr=False)
    input_tokens: int
    output_tokens: int
    sources: tuple[str, ...] = field(repr=False)
    web_search_calls: int


class OpenAIResponses:
    def __init__(
        self,
        api_key: SecretStr | None,
        *,
        transport: httpcore.AsyncConnectionPool | None = None,
        endpoint: str = _ENDPOINT,
    ) -> None:
        token = api_key.get_secret_value() if api_key else None
        if (
            token is None
            and endpoint == _ENDPOINT
            or token is not None
            and (
                not token or len(token) > 4096 or any(not 33 <= ord(char) <= 126 for char in token)
            )
        ):
            raise ResponsesError("invalid_request", may_be_billed=False)
        self._key = api_key
        self._transport = transport
        self._endpoint = endpoint

    async def request_structured(
        self,
        *,
        model: str,
        instructions: str,
        input_text: str,
        schema_name: str,
        schema: dict[str, object],
        max_output_tokens: int,
        web_search: bool = False,
        allowed_domains: tuple[str, ...] = (),
        reasoning_effort: ReasoningEffort | None = None,
        wait_for_result: bool = False,
    ) -> ResponsesResult:
        """Отправить один запрос и вернуть проверенный конверт со счётчиками OpenAI."""
        domains = tuple(dict.fromkeys(domain.lower() for domain in allowed_domains))
        if (
            not _MODEL.fullmatch(model)
            or not _SCHEMA_NAME.fullmatch(schema_name)
            or type(max_output_tokens) is not int
            or max_output_tokens <= 0
            or (reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS)
            or (domains and not web_search)
            or len(domains) > 100
            or any(not _valid_domain(domain) for domain in domains)
        ):
            raise ResponsesError("invalid_request", may_be_billed=False)
        payload: dict[str, object] = {
            "model": model,
            "instructions": instructions,
            "input": input_text,
            "store": False,
            "max_output_tokens": max_output_tokens,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": schema,
                    "strict": True,
                },
            },
        }
        if reasoning_effort is not None:
            payload["reasoning"] = {"effort": reasoning_effort}
        if web_search:
            tool: dict[str, object] = {"type": "web_search", "search_context_size": "low"}
            if domains:
                tool["filters"] = {"allowed_domains": list(domains)}
            payload["tools"] = [tool]
            payload["include"] = ["web_search_call.action.sources"]
            payload["max_tool_calls"] = 1
        try:
            wire = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError):
            raise ResponsesError("invalid_request", may_be_billed=False) from None
        if len(wire) > _MAX_REQUEST_BYTES:
            raise ResponsesError("invalid_request", may_be_billed=False)
        body = await self._post(wire, wait_for_result=wait_for_result)
        return _parse_response(body, web_search=web_search, domains=domains)

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key.get_secret_value()}"} if self._key else {}

    async def _post(self, content: bytes, *, wait_for_result: bool) -> bytes:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            **self._auth_headers(),
        }
        transport = self._transport
        connection = (
            nullcontext(transport)
            if transport is not None
            else httpcore.AsyncConnectionPool(
                ssl_context=httpcore.default_ssl_context(),
                max_connections=1,
                max_keepalive_connections=0,
                retries=0,
            )
        )
        log_context = _EXTERNAL_REQUEST.set(True)
        try:
            async with (
                asyncio.timeout(None if wait_for_result else _TIMEOUT_SECONDS),
                connection as client,
                client.stream(
                    "POST",
                    self._endpoint,
                    headers=list(headers.items()),
                    content=content,
                    extensions={"timeout": {"connect": 4.0, "write": _TIMEOUT_SECONDS}},
                ) as response,
            ):
                if response.status != 200:
                    raise await _http_error(response)
                if not _json_response(response):
                    raise ResponsesError("invalid_response")
                return await _read_body(response, _MAX_RESPONSE_BYTES)
        except (TimeoutError, httpcore.TimeoutException):
            raise ResponsesError("timeout") from None
        except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
            raise ResponsesError("network_error") from None
        finally:
            _EXTERNAL_REQUEST.reset(log_context)


def _valid_domain(domain: str) -> bool:
    return (
        len(domain) <= 253
        and "." in domain
        and all(_DOMAIN_LABEL.fullmatch(label) for label in domain.split("."))
    )


def _json_response(response: httpcore.Response) -> bool:
    media = [value for key, value in response.headers if key.lower() == b"content-type"]
    encodings = [
        value.strip().lower()
        for key, value in response.headers
        if key.lower() == b"content-encoding"
    ]
    return (
        len(media) == 1
        and media[0].split(b";", 1)[0].strip().lower() == b"application/json"
        and encodings in ([], [b"identity"])
    )


async def _read_body(response: httpcore.Response, max_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_stream():
        if len(body) + len(chunk) > max_bytes:
            raise ResponsesError("invalid_response")
        body.extend(chunk)
    return bytes(body)


def _reject_constant(_value: str) -> object:
    raise ValueError("Неконечное числовое значение JSON")


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("Неконечное числовое значение JSON")
    return number


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющееся поле JSON")
        result[key] = value
    return result


def _json_object(body: bytes | str) -> dict[str, object]:
    try:
        value: object = json.loads(
            body.decode() if isinstance(body, bytes) else body,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise ResponsesError("invalid_response") from None
    if not isinstance(value, dict):
        raise ResponsesError("invalid_response")
    return value


def _retry_at(response: httpcore.Response) -> datetime | None:
    values = [value for key, value in response.headers if key.lower() == b"retry-after"]
    if len(values) != 1:
        return None
    now = datetime.now(UTC)
    try:
        raw = values[0].decode("ascii").strip()
        if raw.isdecimal():
            return now + timedelta(seconds=int(raw))
        parsed = parsedate_to_datetime(raw)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None and parsed > now else None
    except (ValueError, OverflowError):
        return None


async def _http_error(response: httpcore.Response) -> ResponsesError:
    retry_at = _retry_at(response)
    if response.status == 429:
        if _json_response(response):
            try:
                error = _json_object(await _read_body(response, _MAX_ERROR_BYTES)).get("error")
            except (
                ResponsesError,
                TimeoutError,
                httpcore.TimeoutException,
                httpcore.NetworkError,
                httpcore.ProtocolError,
                OSError,
            ):
                error = None
            if isinstance(error, dict) and error.get("code") == "insufficient_quota":
                return ResponsesError("quota_exhausted", may_be_billed=False)
        return ResponsesError("rate_limited", may_be_billed=False, retry_at=retry_at)
    if 400 <= response.status < 500 and response.status not in {408, 409}:
        return ResponsesError("request_rejected", may_be_billed=False, retry_at=retry_at)
    return ResponsesError("upstream_error", retry_at=retry_at)


def _tokens(value: object) -> int | None:
    if type(value) is int and 0 <= value < 2**32:
        return value
    return None


def _billable_searches(tool_usage: object, output_count: int | None) -> int | None:
    if tool_usage is None:
        return output_count
    if not isinstance(tool_usage, dict):
        return None
    if "web_search" not in tool_usage:
        return output_count
    search = tool_usage["web_search"]
    if not isinstance(search, dict):
        return None
    count = search.get("num_requests")
    return count if type(count) is int and count >= 0 else None


def _source(value: object, domains: tuple[str, ...]) -> str | None:
    if not isinstance(value, str) or "\\" in value:
        return None
    try:
        url = https_url(value)
        host = urlsplit(url).hostname
    except SourceAdapterError:
        return None
    if not domains or (
        host and any(host == domain or host.endswith("." + domain) for domain in domains)
    ):
        return url
    return None


def _parse_response(body: bytes, *, web_search: bool, domains: tuple[str, ...]) -> ResponsesResult:
    document = _json_object(body)
    usage = document.get("usage")
    input_tokens = _tokens(usage.get("input_tokens")) if isinstance(usage, dict) else None
    output_tokens = _tokens(usage.get("output_tokens")) if isinstance(usage, dict) else None
    output = document.get("output")
    tool_count = (
        sum(isinstance(item, dict) and item.get("type") == "web_search_call" for item in output)
        if isinstance(output, list)
        else None
    )

    billable_searches = _billable_searches(document.get("tool_usage"), tool_count)

    def failure(code: ErrorCode) -> ResponsesError:
        return ResponsesError(
            code,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            web_search_calls=billable_searches,
        )

    status = document.get("status")
    if status == "incomplete":
        raise failure("incomplete")
    if status == "failed":
        raise failure("upstream_error")
    if status != "completed" or not isinstance(output, list) or tool_count is None:
        raise failure("invalid_response")
    model = document.get("model")
    if not isinstance(model, str) or not _MODEL.fullmatch(model) or tool_count > int(web_search):
        raise failure("invalid_response")

    texts: list[str] = []
    citations: dict[str, None] = {}
    consulted: dict[str, None] = {}
    for item in output:
        if not isinstance(item, dict):
            raise failure("invalid_response")
        kind = item.get("type")
        if kind == "reasoning":
            continue
        if kind == "web_search_call":
            if item.get("status") != "completed":
                raise failure("incomplete")
            action = item.get("action")
            if isinstance(action, dict):
                _add_sources(consulted, action.get("sources"), domains)
            continue
        if kind != "message" or item.get("role") != "assistant":
            raise failure("invalid_response")
        if item.get("status") != "completed":
            raise failure("incomplete")
        content = item.get("content")
        if not isinstance(content, list):
            raise failure("invalid_response")
        for part in content:
            if not isinstance(part, dict):
                raise failure("invalid_response")
            if part.get("type") == "refusal":
                raise failure("refused")
            value = part.get("text")
            if part.get("type") != "output_text" or not isinstance(value, str):
                raise failure("invalid_response")
            texts.append(value)
            _add_sources(citations, part.get("annotations"), domains, citations_only=True)

    if len(texts) != 1:
        raise failure("invalid_response")
    try:
        data = _json_object(texts[0])
    except ResponsesError:
        raise failure("invalid_response") from None
    if input_tokens is None or output_tokens is None or billable_searches is None:
        raise failure("invalid_usage")
    sources = tuple(citations | consulted) if web_search else ()
    return ResponsesResult(model, data, input_tokens, output_tokens, sources, billable_searches)


def _add_sources(
    target: dict[str, None],
    items: object,
    domains: tuple[str, ...],
    *,
    citations_only: bool = False,
) -> None:
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict) or (citations_only and item.get("type") != "url_citation"):
            continue
        url = _source(item.get("url"), domains)
        if url is not None:
            target[url] = None
