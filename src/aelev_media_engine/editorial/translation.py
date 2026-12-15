import asyncio
import re
from typing import Annotated, Literal, Protocol

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.material_policy import preserves_story_paragraphs
from aelev_media_engine.editorial.model_admission import record_model_admission
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.service import (
    MAX_DRAFT_TEXT,
    MAX_DRAFT_TITLE,
    save_generated_translation,
)
from aelev_media_engine.editorial.translation_input import translation_input
from aelev_media_engine.editorial.translation_jobs import parse_translation_job
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.worker import Handler, LostLease, PreparedHandler, RetryJob

_PROVIDER_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,79}")
_PROVIDER_TIMEOUT_SECONDS = 20.0
_MODEL_ADMISSION_ACTION = "translation.model_admitted"


def _valid_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("Текст перевода должен содержать допустимые символы")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Текст перевода должен быть в UTF-8") from None
    return value


type TranslationText = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_DRAFT_TEXT), AfterValidator(_valid_text)
]


type TranslationTitle = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DRAFT_TITLE),
    AfterValidator(_valid_text),
]


class TranslationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    source_language: Language
    target_language: Language
    title: TranslationTitle | None = Field(default=None, repr=False)
    text: TranslationText = Field(repr=False)
    schema_version: Literal[2] = 2
    prompt_version: Literal["v5"] = "v5"


class TranslationResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    target_language: Language
    title: TranslationTitle | None = Field(default=None, repr=False)
    text: TranslationText = Field(repr=False)


class TranslationProvider(Protocol):
    @property
    def provider(self) -> str: ...

    async def translate(self, request: TranslationRequest) -> TranslationResult: ...


class TranslationProviderError(RuntimeError):
    """Ошибка перевода с безопасным сообщением для очереди."""


async def _skip_translation(_session: AsyncSession, _lease: Lease) -> None:
    pass


def build_translation_handler(provider: TranslationProvider) -> PreparedHandler:
    provider_id = provider.provider
    if not isinstance(provider_id, str) or _PROVIDER_ID.fullmatch(provider_id) is None:
        raise ValueError("Некорректный идентификатор поставщика перевода")

    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        job = parse_translation_job(lease)
        async with sessions.begin() as session:
            source = await translation_input(session, job)
            if source is None:
                return _skip_translation
            request = TranslationRequest(
                source_language=source.source_language,
                target_language=source.target_language,
                title=source.title,
                text=source.text,
            )
            if not await record_model_admission(
                session, lease, action=_MODEL_ADMISSION_ACTION, expires_at=source.expires_at
            ):
                return _skip_translation
        now = utc_now()
        remaining = (lease.expires_at - now).total_seconds()
        if remaining <= 0:
            raise LostLease
        if source.expired_at(now):
            return _skip_translation
        try:
            async with asyncio.timeout(min(remaining, _PROVIDER_TIMEOUT_SECONDS)):
                raw_result = await provider.translate(request)
        except RetryJob:
            raise
        except Exception:
            raise TranslationProviderError("Поставщик перевода недоступен") from None

        try:
            result = TranslationResult.model_validate(raw_result)
        except ValidationError:
            raise TranslationProviderError("Некорректный ответ поставщика перевода") from None
        if result.target_language != request.target_language:
            raise TranslationProviderError("Поставщик вернул перевод на другой язык")
        if (result.title is None) != (request.title is None):
            raise TranslationProviderError("Поставщик неверно перевёл заголовок")
        if not preserves_story_paragraphs(source.kind, source.text, result.text):
            raise TranslationProviderError("Перевод должен сохранить четыре абзаца новости")

        async def apply(session: AsyncSession, lease: Lease) -> None:
            current = await translation_input(session, job, lock=True)
            if current is None:
                return
            if current != source:
                raise RetryJob(utc_now())
            await save_generated_translation(
                session,
                job,
                author_id=current.author_id,
                title=result.title,
                text=result.text,
                job_id=lease.job_id,
                provider=provider_id,
            )
            if job.approval_id is not None:
                from aelev_media_engine.publication.variants import prepare_review_variants

                await prepare_review_variants(session, job.draft_id, job.approval_id)

        return apply

    return PreparedHandler(prepare)
