import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpcore
import pytest
from pydantic import SecretStr

from aelev_media_engine.ai.anthropic import AnthropicMessages
from aelev_media_engine.ai.responses import ResponsesError
from aelev_media_engine.setup_config import ModelConnection, ModelInput
from aelev_media_engine.setup_db import InstallationError
from aelev_media_engine.setup_web import check_model, model_options, with_saved_model_key


@pytest.mark.parametrize(
    ("provider", "base", "catalog_path"),
    [
        ("anthropic", "https://api.anthropic.com/v1", "/models"),
        ("deepseek", "https://api.deepseek.com", "/models"),
        ("kimi", "https://api.moonshot.ai/v1", "/models"),
        ("xai", "https://api.x.ai/v1", "/language-models"),
    ],
)
async def test_installer_checks_model_returned_for_key(
    provider: str, base: str, catalog_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "fixture-" + provider
    model = provider + "-fixture"
    calls: list[str] = []

    @asynccontextmanager
    async def stream(
        _pool: Any, method: str, url: str, *, headers: list[tuple[str, str]], **kwargs: Any
    ) -> AsyncIterator[httpcore.Response]:
        auth = dict(headers)
        if provider == "anthropic":
            assert auth["x-api-key"] == key
            assert auth["anthropic-version"] == "2023-06-01"
            assert "Authorization" not in auth
        else:
            assert auth["Authorization"] == f"Bearer {key}"
        calls.append(url)
        reply: dict[str, Any]
        if method == "GET":
            if provider == "anthropic" and url == base + catalog_path:
                reply = {"data": [], "has_more": True, "last_id": "page+1"}
            elif provider == "xai":
                assert url == base + catalog_path
                reply = {
                    "models": [
                        {
                            "id": model,
                            "output_modalities": ["text"],
                            "prompt_text_token_price": 20_000,
                            "completion_text_token_price": 60_000,
                            "completion_text_token_price_long_context": 75_000,
                        },
                        {"id": "other", "output_modalities": ["video"]},
                    ]
                }
            else:
                suffix = "?after_id=page%2B1" if provider == "anthropic" else ""
                assert url == base + catalog_path + suffix
                reply = {"data": [{"id": model}, {"id": "text-embedding"}]}
        else:
            assert method == "POST"
            payload = json.loads(kwargs["content"])
            assert payload["model"] == model
            if provider == "anthropic":
                assert url == base + "/messages"
                tool = payload["tools"][0]
                assert tool["input_schema"]["required"] == ["connected"]
                reply = {
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "name": tool["name"], "input": {"connected": True}}
                    ],
                    "usage": {"input_tokens": 8, "output_tokens": 4},
                }
            else:
                assert url == base + "/chat/completions"
                assert payload["response_format"] == {"type": "json_object"}
                assert "JSON" in payload["messages"][0]["content"]
                reply = {
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": '{"connected":true}'}}
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                }
        yield httpcore.Response(
            200, headers={"Content-Type": "application/json"}, content=json.dumps(reply).encode()
        )

    monkeypatch.setattr(httpcore.AsyncConnectionPool, "stream", stream)
    config = {"provider": provider, "api_key": key}
    with pytest.raises(InstallationError, match="Введите ключ"):
        await model_options(ModelConnection.model_validate({"provider": provider}))
    assert await model_options(ModelConnection.model_validate(config)) == {
        "models": [{"id": model, "priced": provider == "xai"}]
    }
    with pytest.raises(InstallationError, match="модель недоступна"):
        await check_model(ModelInput.model_validate({**config, "model": "unlisted"}))
    result = await check_model(ModelInput.model_validate({**config, "model": model}))
    assert result.model == model
    if provider == "xai":
        assert (result.input_price, result.output_price) == (Decimal(2), Decimal("7.5"))
    assert sum(url.endswith(("/messages", "/chat/completions")) for url in calls) == 1
    saved = ModelInput.model_validate({"provider": "openai", "model": "old", "api_key": "old-key"})
    assert (
        with_saved_model_key(ModelConnection.model_validate({"provider": provider}), saved).api_key
        is None
    )


@pytest.mark.parametrize(
    ("stop", "name", "usage", "code"),
    [
        ("max_tokens", "answer", {}, "incomplete"),
        ("refusal", "answer", {}, "refused"),
        ("tool_use", "another", {}, "invalid_response"),
        ("tool_use", "answer", {"input_tokens": False, "output_tokens": 1}, "invalid_usage"),
    ],
)
async def test_claude_rejects_incomplete_or_invalid_result(
    stop: str, name: str, usage: dict[str, object], code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def post(_wire: bytes) -> bytes:
        return json.dumps(
            {
                "stop_reason": stop,
                "content": [{"type": "tool_use", "name": name, "input": {}}],
                "usage": usage,
            }
        ).encode()

    client = AnthropicMessages(SecretStr("fixture"))
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(ResponsesError) as error:
        await client.request_structured(
            model="claude-fixture",
            instructions="Respond.",
            input_text="Hello",
            schema_name="answer",
            schema={"type": "object"},
            max_output_tokens=1024,
        )
    assert error.value.code == code
