import json
import os
import re
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from aelev_media_engine.ai.responses import REASONING_EFFORTS, ReasoningEffort
from aelev_media_engine.editorial.selection import SelectionTopic

type AiTask = Literal[
    "translation",
    "evidence",
    "fact_check",
    "development_news",
    "selection",
    "forward_comment",
    "shortening",
]
type USD = Annotated[Decimal, Field(ge=0, le=1_000_000, allow_inf_nan=False)]
type ModelName = Annotated[
    str, StringConstraints(min_length=1, max_length=120, pattern=r"^[a-zA-Z0-9_:.\-/]+$")
]

type HostedProvider = Literal["anthropic", "deepseek", "kimi", "xai"]
HOSTED_ENDPOINTS: dict[HostedProvider, str] = {
    "anthropic": "https://api.anthropic.com/v1",
    "deepseek": "https://api.deepseek.com",
    "kimi": "https://api.moonshot.ai/v1",
    "xai": "https://api.x.ai/v1",
}


def hosted_provider(endpoint: str | None) -> HostedProvider | None:
    return next((name for name, url in HOSTED_ENDPOINTS.items() if url == endpoint), None)


def provider_url(value: str) -> str:
    if (
        len(value) > 1024
        or any(char.isspace() or ord(char) < 32 for char in value)
        or "\\" in value
    ):
        raise ValueError("Проверьте адрес сервиса")
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.port == 0
    ):
        raise ValueError("Укажите адрес сервиса без учётных данных и параметров")
    return value.rstrip("/")


DEFAULT_MODEL = "gpt-6-luna"
SOL_MODEL = "gpt-6.2-sol"
ASTRA_MODEL = "gpt-6.3-astra"
TERRA_MODEL = "gpt-6.1-terra"


def reasoning_options(model: str) -> tuple[ReasoningEffort, ...]:
    if model in (DEFAULT_MODEL, TERRA_MODEL, "gpt-6-sol"):
        return REASONING_EFFORTS
    if model in (SOL_MODEL, ASTRA_MODEL, "gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-astra"):
        return REASONING_EFFORTS[1:]
    return ()


class DevelopmentModels(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    editor_model: ModelName
    writer_model: ModelName
    reviewer_model: ModelName = Field(default_factory=lambda fields: fields["editor_model"])
    reviewer_effort: ReasoningEffort | None = None
    editor_effort: ReasoningEffort | None = None
    writer_effort: ReasoningEffort | None = None

    def check_efforts(self, *, openai: bool) -> None:
        for model, effort in (
            (self.editor_model, self.editor_effort),
            (self.writer_model, self.writer_effort),
            (self.reviewer_model, self.reviewer_effort),
        ):
            if effort is not None and (not openai or effort not in reasoning_options(model)):
                raise ValueError("Уровень рассуждения недоступен для выбранной модели")

    def review_effort(self) -> ReasoningEffort | None:
        if self.reviewer_effort is not None:
            return self.reviewer_effort
        if self.reviewer_model == SOL_MODEL:
            return "xhigh"
        return "low" if self.reviewer_model == DEFAULT_MODEL else None

    def effort(self, *, editor: bool) -> ReasoningEffort | None:
        if editor:
            if self.editor_effort is not None:
                return self.editor_effort
            if self.editor_model == SOL_MODEL:
                return "xhigh"
            return "low" if self.editor_model == DEFAULT_MODEL else None
        if self.writer_effort is not None:
            return self.writer_effort
        if self.writer_model == SOL_MODEL:
            return "xhigh"
        return "none" if self.writer_model == DEFAULT_MODEL else None


_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
_DEFAULT_SELECTION_TOPICS = (
    "Рыночные исследования и торговая практика",
    "Рыночная теория и сложные системы",
    "Разработка и инженерные практики",
    "Искусственный интеллект и открытое ПО",
)
_DEFAULT_EVIDENCE_DOMAINS = (
    "bankofengland.co.uk",
    "bls.gov",
    "cftc.gov",
    "developer.mozilla.org",
    "docs.python.org",
    "europa.eu",
    "federalreserve.gov",
    "gov.uk",
    "imf.org",
    "oecd.org",
    "postgresql.org",
    "sec.gov",
    "w3.org",
    "worldbank.org",
)


def microusd(amount: Decimal) -> int:
    return int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


class ModelPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    input_usd_per_million: USD
    output_usd_per_million: USD
    search_input_tokens_per_call: Annotated[int, Field(ge=0, le=1_000_000)] = 0
    fixed_search_input_tokens_per_call: Annotated[int, Field(ge=0, le=1_000_000)] = 0
    long_context_threshold: Annotated[int, Field(ge=1, le=1_000_000)] | None = None

    def cost_microusd(self, input_tokens: int, output_tokens: int, search_calls: int = 0) -> int:
        billable_input = input_tokens + search_calls * self.fixed_search_input_tokens_per_call
        input_cost = billable_input * self.input_usd_per_million
        output_cost = output_tokens * self.output_usd_per_million
        if self.long_context_threshold is not None and billable_input > self.long_context_threshold:
            input_cost *= 2
            output_cost *= Decimal("1.5")
        return int((input_cost + output_cost).to_integral_value(rounding=ROUND_CEILING)) + (
            search_calls * 10_000
        )


_DEFAULT_PRICE = ModelPrice(
    # Верхняя ставка GPT-6 Luna с записью в кеш в стандартном режиме.
    input_usd_per_million=Decimal("0.125"),
    output_usd_per_million=Decimal("0.50"),
    search_input_tokens_per_call=922_000,
    long_context_threshold=272_000,
)
_MINI_PRICE = ModelPrice(
    input_usd_per_million=Decimal("0.40"),
    output_usd_per_million=Decimal("1.60"),
    search_input_tokens_per_call=8_000,
    fixed_search_input_tokens_per_call=8_000,
)
_NANO_PRICE = ModelPrice(
    input_usd_per_million=Decimal("0.20"),
    output_usd_per_million=Decimal("1.25"),
    search_input_tokens_per_call=400_000,
)
_DEFAULT_PRICES = {
    DEFAULT_MODEL: _DEFAULT_PRICE,
    TERRA_MODEL: ModelPrice(
        input_usd_per_million=Decimal("1.25"),
        output_usd_per_million=Decimal("5"),
        search_input_tokens_per_call=922_000,
        long_context_threshold=272_000,
    ),
    ASTRA_MODEL: ModelPrice(
        input_usd_per_million=Decimal("10"),
        output_usd_per_million=Decimal("40"),
        search_input_tokens_per_call=922_000,
        long_context_threshold=272_000,
    ),
    SOL_MODEL: ModelPrice(
        input_usd_per_million=Decimal("2.5"),
        output_usd_per_million=Decimal("10"),
        search_input_tokens_per_call=922_000,
        long_context_threshold=272_000,
    ),
    "gpt-4.1-mini": _MINI_PRICE,
    "gpt-4.1-mini-2025-04-14": _MINI_PRICE,
    "gpt-5.4-nano": _NANO_PRICE,
    "gpt-5.4-nano-2026-03-17": _NANO_PRICE,
}


class OpenAISettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    api_key: SecretStr | None = None
    api_base: str | None = None
    chat_format: Literal["json_object", "json_schema"] = "json_object"
    search_url: str | None = None
    translation_model: ModelName = DEFAULT_MODEL
    fact_check_model: ModelName = DEFAULT_MODEL
    evidence_model: ModelName = DEFAULT_MODEL
    development_news_model: ModelName = Field(
        default_factory=lambda fields: DEFAULT_MODEL if fields["api_base"] else SOL_MODEL
    )
    development_reviewer_effort: ReasoningEffort | None = None
    development_reviewer_model: ModelName = Field(
        default_factory=lambda fields: (
            fields["development_news_model"] if fields["api_base"] else SOL_MODEL
        )
    )
    development_editor_effort: ReasoningEffort | None = None
    development_news_effort: ReasoningEffort | None = None
    development_editor_model: ModelName = Field(
        default_factory=lambda fields: (
            fields["development_news_model"] if fields["api_base"] else SOL_MODEL
        )
    )
    selection_model: ModelName = DEFAULT_MODEL
    forward_comment_model: ModelName = DEFAULT_MODEL
    selection_topics: Annotated[tuple[SelectionTopic, ...], Field(min_length=1, max_length=25)] = (
        _DEFAULT_SELECTION_TOPICS
    )
    monthly_budget_usd: USD = Decimal(0)
    task_limits_usd: dict[AiTask, USD] = Field(default_factory=dict)
    model_prices: dict[ModelName, ModelPrice] = Field(default_factory=dict)
    evidence_domains: tuple[str, ...] = _DEFAULT_EVIDENCE_DOMAINS

    @field_validator("api_base", "search_url")
    @classmethod
    def validate_provider_url(cls, value: str | None) -> str | None:
        return provider_url(value) if value else None

    @property
    def development(self) -> DevelopmentModels:
        return DevelopmentModels(
            editor_model=self.development_editor_model,
            reviewer_model=self.development_reviewer_model,
            reviewer_effort=self.development_reviewer_effort,
            writer_model=self.development_news_model,
            editor_effort=self.development_editor_effort,
            writer_effort=self.development_news_effort,
        )

    @model_validator(mode="after")
    def protect_key(self) -> Self:
        self.development.check_efforts(openai=self.api_base is None)
        if self.api_key and self.api_base and not self.api_base.startswith("https://"):
            raise ValueError("Для передачи ключа API требуется HTTPS")
        return self

    @field_validator("task_limits_usd", "model_prices", "selection_topics", mode="before")
    @classmethod
    def read_json_setting(cls, value: object) -> object:
        return json.loads(value) if isinstance(value, str) else value

    @field_validator("evidence_domains", mode="before")
    @classmethod
    def read_domains(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(domain.strip().lower().rstrip(".") for domain in value.split(","))
        return value

    @field_validator("evidence_domains")
    @classmethod
    def validate_domains(cls, domains: tuple[str, ...]) -> tuple[str, ...]:
        if not 1 <= len(domains) <= 50 or any(not _DOMAIN.fullmatch(domain) for domain in domains):
            raise ValueError("Укажите от 1 до 50 публичных доменов официальных источников")
        return tuple(dict.fromkeys(domains))

    @classmethod
    def from_environment(cls) -> Self:
        return cls.model_validate(
            {
                name: value
                for name in cls.model_fields
                if (value := os.environ.get(f"AELEV_MEDIA_OPENAI_{name.upper()}"))
            }
        )

    def price(self, model: str) -> ModelPrice | None:
        return self.model_prices.get(model) or (
            None if self.api_base else _DEFAULT_PRICES.get(model)
        )
