"""Клиенты совместимых моделей и независимого поиска."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from typing import Literal
from urllib.parse import urlencode

import httpcore
from pydantic import SecretStr

from aelev_media_engine.ai.responses import (
    _MAX_REQUEST_BYTES,
    OpenAIResponses,
    ReasoningEffort,
    ResponsesError,
    ResponsesResult,
    _json_object,
    _json_response,
    _read_body,
)

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:.\-/]{0,119}")


class ChatCompletions(OpenAIResponses):
    def __init__(
        self,
        api_base: str,
        api_key: SecretStr | None,
        *,
        response_format: Literal["json_object", "json_schema"] = "json_object",
        transport: httpcore.AsyncConnectionPool | None = None,
    ) -> None:
        super().__init__(api_key, endpoint=f"{api_base}/chat/completions", transport=transport)
        self._format = response_format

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
        if not _MODEL.fullmatch(model) or max_output_tokens <= 0 or web_search:
            raise ResponsesError("invalid_request", may_be_billed=False)
        contract = json.dumps(schema, ensure_ascii=False)
        response_format: dict[str, object] = {"type": self._format}
        if self._format == "json_schema":
            response_format["json_schema"] = {"name": schema_name, "schema": schema, "strict": True}
        wire = json.dumps(
            {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"{instructions}\nReturn a JSON object matching this schema: {contract}"
                        ),
                    },
                    {"role": "user", "content": input_text},
                ],
                "response_format": response_format,
                "max_tokens": max_output_tokens,
                "stream": False,
            },
            ensure_ascii=False,
        ).encode()
        if len(wire) > _MAX_REQUEST_BYTES:
            raise ResponsesError("invalid_request", may_be_billed=False)
        raw = await self._post(wire, wait_for_result=wait_for_result)
        return _chat_result(raw, model)


def _chat_result(raw: bytes, model: str) -> ResponsesResult:
    try:
        envelope = _json_object(raw)
        choices = envelope["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError
        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise ResponsesError("incomplete")
        message = choice["message"]
        if message.get("refusal"):
            raise ResponsesError("refused")
        data = _json_object(message["content"])
        usage = envelope.get("usage")
        if not isinstance(usage, Mapping):
            raise ResponsesError("invalid_usage")
        input_tokens, output_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if (
            not isinstance(input_tokens, int)
            or isinstance(input_tokens, bool)
            or input_tokens < 0
            or not isinstance(output_tokens, int)
            or isinstance(output_tokens, bool)
            or output_tokens < 0
        ):
            raise ResponsesError("invalid_usage")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ResponsesError("invalid_response") from None
    return ResponsesResult(model, data, input_tokens, output_tokens, (), 0)


class SearchUnavailable(RuntimeError):
    pass


async def search_urls(base: str, phrase: str, domains: tuple[str, ...]) -> tuple[str, ...]:
    term = phrase.strip()
    if not term:
        return ()
    # Политика проверки всё равно сверяет имя сервера каждого найденного адреса.
    domain_filter = " OR ".join(f"site:{name}" for name in domains[:6])
    query = urlencode(
        {"q": f"{term} ({domain_filter})" if domain_filter else term, "format": "json"}
    )
    try:
        async with (
            asyncio.timeout(8),
            httpcore.AsyncConnectionPool(ssl_context=httpcore.default_ssl_context()) as client,
            client.stream(
                "GET", f"{base}/search?{query}", headers=[("Accept", "application/json")]
            ) as response,
        ):
            if response.status != 200 or not _json_response(response):
                raise SearchUnavailable("Сервис поиска не вернул JSON")
            body = _json_object(await _read_body(response, 262_144))
        rows = body["results"]
        if not isinstance(rows, list):
            raise ValueError
        return tuple(
            item["url"]
            for item in rows[:30]
            if isinstance(item, dict) and isinstance(item.get("url"), str)
        )
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        TimeoutError,
        ResponsesError,
        TypeError,
        KeyError,
        ValueError,
    ):
        raise SearchUnavailable("Не удалось выполнить запрос поиска") from None
