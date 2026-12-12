"""Получение структурированного результата через Claude Messages API."""

import json

from pydantic import SecretStr

from aelev_media_engine.ai.responses import (
    _MAX_REQUEST_BYTES,
    _MODEL,
    _SCHEMA_NAME,
    OpenAIResponses,
    ReasoningEffort,
    ResponsesError,
    ResponsesResult,
    _json_object,
    _tokens,
)
from aelev_media_engine.ai.settings import HOSTED_ENDPOINTS


def anthropic_headers(key: str) -> dict[str, str]:
    return {"x-api-key": key, "anthropic-version": "2023-06-01"}


class AnthropicMessages(OpenAIResponses):
    def __init__(self, key: SecretStr) -> None:
        super().__init__(key, endpoint=f"{HOSTED_ENDPOINTS['anthropic']}/messages")

    def _auth_headers(self) -> dict[str, str]:
        assert self._key is not None
        return anthropic_headers(self._key.get_secret_value())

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
        if (
            not _MODEL.fullmatch(model)
            or not _SCHEMA_NAME.fullmatch(schema_name)
            or max_output_tokens <= 0
            or web_search
            or allowed_domains
        ):
            raise ResponsesError("invalid_request", may_be_billed=False)
        wire = json.dumps(
            {
                "model": model,
                "max_tokens": max_output_tokens,
                "system": f"{instructions}\nReturn the result by calling {schema_name} once.",
                "messages": [{"role": "user", "content": input_text}],
                "tools": [
                    {
                        "name": schema_name,
                        "description": "Return the result.",
                        "input_schema": schema,
                    }
                ],
            },
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        if len(wire) > _MAX_REQUEST_BYTES:
            raise ResponsesError("invalid_request", may_be_billed=False)
        envelope = _json_object(await self._post(wire, wait_for_result=wait_for_result))
        stop = envelope.get("stop_reason")
        if stop == "refusal":
            raise ResponsesError("refused")
        if stop in ("max_tokens", "model_context_window_exceeded"):
            raise ResponsesError("incomplete")
        blocks = envelope.get("content")
        if stop != "tool_use" or not isinstance(blocks, list):
            raise ResponsesError("invalid_response")
        calls = [
            block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        if len(calls) != 1 or calls[0].get("name") != schema_name:
            raise ResponsesError("invalid_response")
        data = calls[0].get("input")
        if not isinstance(data, dict):
            raise ResponsesError("invalid_response")
        usage = envelope.get("usage")
        if not isinstance(usage, dict):
            raise ResponsesError("invalid_usage")
        input_tokens = _tokens(usage.get("input_tokens"))
        output_tokens = _tokens(usage.get("output_tokens"))
        if input_tokens is None or output_tokens is None:
            raise ResponsesError("invalid_usage")
        return ResponsesResult(model, data, input_tokens, output_tokens, (), 0)
