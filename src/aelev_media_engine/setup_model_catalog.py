"""Доступные модели и тарифы для мастера установки."""

import asyncio
import re
from decimal import Decimal, DecimalException
from time import monotonic
from typing import cast
from urllib.parse import urlencode

import httpcore
from pydantic import TypeAdapter, ValidationError

from aelev_media_engine.ai.anthropic import anthropic_headers
from aelev_media_engine.ai.responses import ResponsesError, _json_object, _json_response, _read_body
from aelev_media_engine.ai.settings import HOSTED_ENDPOINTS, ModelName, ModelPrice, OpenAISettings
from aelev_media_engine.setup_config import ModelConnection
from aelev_media_engine.setup_db import InstallationError

_OPENAI = "https://api.openai.com/v1"
_GEMINI = "https://generativelanguage.googleapis.com/v1beta"
_OPENROUTER = "https://openrouter.ai/api/v1"
_PRICING = {
    "openai": "https://developers.openai.com/api/docs/pricing.md",
    "gemini": "https://aistudio.google.com/docs/pricing.md",
}
_DOLLARS = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)")
_TEXT_OPENAI = re.compile(r"(?:gpt-[0-9]|chat-latest|o[0-9])")
_NON_TEXT = re.compile(
    r"(?:^|[-:])(?:audio|image|realtime|transcribe|tts|live|embedding|codex)(?:[-:]|$)"
)
_GEMINI_SECTION = re.compile(r'^## .+?{% id="([\w.-]+)" %}\s*$', re.MULTILINE)
_MODEL_NAME = TypeAdapter(cast(type[str], ModelName))
_FREE = ModelPrice(input_usd_per_million=Decimal(0), output_usd_per_million=Decimal(0))
_price_cache: dict[str, tuple[float, dict[str, ModelPrice]]] = {}


def checked_endpoint(data: ModelConnection) -> str | None:
    endpoint = data.endpoint()
    if data.provider == "compatible" and endpoint is None:
        raise InstallationError("Укажите базовый адрес API модели.")
    if data.provider not in ("compatible", "ollama", "disabled") and data.api_key is None:
        raise InstallationError("Введите ключ API.")
    if data.api_key is not None and endpoint and not endpoint.startswith("https://"):
        raise InstallationError("Для передачи ключа API требуется HTTPS.")
    return endpoint


async def _get(url: str, headers: list[tuple[str, str]]) -> bytes:
    async with (
        asyncio.timeout(8),
        httpcore.AsyncConnectionPool(ssl_context=httpcore.default_ssl_context()) as client,
        client.stream("GET", url, headers=[*headers, ("Accept-Encoding", "identity")]) as response,
    ):
        if response.status in (401, 403):
            raise InstallationError("Поставщик отклонил ключ API или не разрешил чтение моделей.")
        if response.status != 200 or (
            ("Accept", "application/json") in headers and not _json_response(response)
        ):
            raise ResponsesError("invalid_response")
        return await _read_body(response, 2 * 1024 * 1024)


async def _model_rows(data: ModelConnection, endpoint: str | None) -> list[object]:
    base = endpoint or _OPENAI
    url = f"{base}/models"
    key = data.api_key.get_secret_value() if data.api_key else None
    headers = [("Accept", "application/json")]
    native_gemini = base == f"{_GEMINI}/openai" and data.provider == "gemini"
    anthropic = base == HOSTED_ENDPOINTS["anthropic"]
    grok = data.provider == "xai"
    if grok:
        url = f"{base}/language-models"
    if native_gemini and key:
        url, headers = f"{_GEMINI}/models", [*headers, ("x-goog-api-key", key)]
    elif anthropic and key:
        headers.extend(anthropic_headers(key).items())
    elif key:
        headers.append(("Authorization", f"Bearer {key}"))
    if base == _OPENROUTER and key:
        url = f"{base}/models/user"
    rows: list[object] = []
    query = ""
    try:
        for _ in range(10):
            body = _json_object(await _get(url + query, headers))
            page = body.get("models" if native_gemini or grok else "data")
            if not isinstance(page, list):
                raise ResponsesError("invalid_response")
            rows.extend(page)
            if anthropic and body.get("has_more") is True:
                cursor = body.get("last_id")
                if not isinstance(cursor, str) or not cursor:
                    raise ResponsesError("invalid_response")
                query = "?" + urlencode({"after_id": cursor})
                continue
            token = body.get("nextPageToken")
            if not native_gemini or not isinstance(token, str) or not token:
                return rows
            query = "?" + urlencode({"pageToken": token})
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        TimeoutError,
        ResponsesError,
        ValueError,
    ):
        raise InstallationError(
            "Не удалось загрузить модели. Проверьте подключение и повторите запрос."
        ) from None
    raise InstallationError("Поставщик вернул слишком много страниц списка моделей.")


def _price(input_rate: Decimal, output_rate: Decimal) -> ModelPrice | None:
    try:
        return ModelPrice(input_usd_per_million=input_rate, output_usd_per_million=output_rate)
    except ValidationError:
        return None


def _openai_prices(source: str) -> dict[str, ModelPrice]:
    standard = re.search(r"^### Standard pricing data\s*$([\s\S]*?)(?=^### |\Z)", source, re.M)
    if not standard:
        return {}
    result = {}
    columns: list[str] = []
    for line in standard[1].splitlines():
        if not line.startswith("|"):
            continue
        model, *cells = (cell.strip() for cell in line.strip("|").split("|"))
        if model == "Model":
            columns = cells
            continue
        if not _TEXT_OPENAI.match(model) or len(cells) != len(columns):
            continue
        rates = {
            column.lower(): Decimal(cell[1:])
            for column, cell in zip(columns, cells, strict=True)
            if _DOLLARS.fullmatch(cell)
        }
        inputs = [
            rate
            for name, rate in rates.items()
            if name
            in (
                "input",
                "short context input",
                "long context input",
                "short context 30m write",
                "long context 30m write",
            )
        ]
        outputs = [
            rate
            for name, rate in rates.items()
            if name
            in (
                "output",
                "short context output",
                "long context output",
            )
        ]
        if inputs and outputs and (price := _price(max(inputs), max(outputs))):
            result[model.split()[0]] = price
    return result


def _gemini_prices(source: str) -> dict[str, ModelPrice]:
    sections = _GEMINI_SECTION.split(source)
    result = {}
    for model, content in zip(sections[1::2], sections[2::2], strict=True):
        if not model.startswith(("gemini-", "gemma-")) or _NON_TEXT.search(model):
            continue
        standard = re.search(r'{% tab title="Standard" %}(.*?){% /tab %}', content, re.S)
        if not standard or "Paid Tier, per 1M tokens in USD" not in standard[1]:
            continue
        rates = {}
        for kind in ("Input", "Output"):
            row = re.search(
                rf"(?m)^\s*\* {kind} price[^\n]*\n(.*?)(?=^\s*---|\Z)", standard[1], re.S
            )
            if row and (matches := _DOLLARS.findall(row[1])):
                rates[kind] = max(map(Decimal, matches))
        if rates.keys() >= {"Input", "Output"} and (
            price := _price(rates["Input"], rates["Output"])
        ):
            result[model] = price
    return result


async def _public_prices(provider: str) -> dict[str, ModelPrice]:
    if provider not in _PRICING:
        return {}
    if (cached := _price_cache.get(provider)) and cached[0] > monotonic():
        return cached[1]
    try:
        source = (await _get(_PRICING[provider], [("Accept", "text/markdown")])).decode()
        prices = _openai_prices(source) if provider == "openai" else _gemini_prices(source)
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        TimeoutError,
        ResponsesError,
        InstallationError,
        ValueError,
    ):
        prices = {}
    _price_cache[provider] = (monotonic() + (300 if prices else 30), prices)
    return prices


def _openrouter_price(row: dict[str, object]) -> ModelPrice | None:
    pricing = row.get("pricing")
    if not isinstance(pricing, dict):
        return None
    try:
        if Decimal(pricing.get("request") or "0") or Decimal(
            pricing.get("internal_reasoning") or "0"
        ):
            return None
        return _price(
            Decimal(pricing["prompt"]) * 1_000_000, Decimal(pricing["completion"]) * 1_000_000
        )
    except (DecimalException, KeyError, TypeError, ValueError):
        return None


def _xai_price(row: dict[str, object]) -> ModelPrice | None:
    rates = []
    for name in ("prompt_text_token_price", "completion_text_token_price"):
        standard = row.get(name)
        long_context = row.get(name + "_long_context", 0)
        if type(standard) is not int or type(long_context) is not int:
            return None
        if min(standard, long_context) < 0:
            return None
        # Каталог указывает центы США за 100 миллионов токенов.
        rates.append(Decimal(max(standard, long_context)) / 10_000)
    return _price(rates[0], rates[1])


async def available_models(data: ModelConnection) -> dict[str, ModelPrice | None]:
    if data.provider == "disabled":
        return {}
    endpoint = checked_endpoint(data)
    native_gemini = endpoint == f"{_GEMINI}/openai" and data.provider == "gemini"
    provider = data.provider if data.provider != "gemini" or native_gemini else "compatible"
    rows, prices = await asyncio.gather(_model_rows(data, endpoint), _public_prices(provider))
    result = {}
    defaults = OpenAISettings()
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = row.get("name" if native_gemini else "id")
        if not isinstance(model, str):
            continue
        if provider == "xai":
            outputs = row.get("output_modalities")
            if not isinstance(outputs, list) or "text" not in outputs:
                continue
        if native_gemini:
            methods = row.get("supportedGenerationMethods")
            if not isinstance(methods, list) or "generateContent" not in methods:
                continue
            model = model.removeprefix("models/")
        if _NON_TEXT.search(model) or (provider == "openai" and not _TEXT_OPENAI.match(model)):
            continue
        try:
            _MODEL_NAME.validate_python(model)
        except ValidationError:
            continue
        price = prices.get(model)
        if provider == "openai" and price is None:
            price = defaults.price(model)
        elif provider == "ollama" and not model.endswith((":cloud", "-cloud")):
            price = _FREE
        elif provider == "xai":
            price = _xai_price(row)
        elif endpoint == _OPENROUTER:
            architecture = row.get("architecture")
            modalities = (
                architecture.get("output_modalities") if isinstance(architecture, dict) else None
            )
            if isinstance(modalities, list) and "text" not in modalities:
                continue
            price = _openrouter_price(row)
        result[model] = price
    return dict(sorted(result.items()))
