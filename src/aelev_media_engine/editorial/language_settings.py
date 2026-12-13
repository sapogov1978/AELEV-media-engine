from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.models import EditorialLanguageSettings, Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    record_audit,
)
from aelev_media_engine.security.api import BearerCredentials, require_api_session


class LanguageSettingsView(BaseModel):
    version: int
    primary_language: Language
    languages: tuple[Language, ...]


class LanguageSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="Значение version из ответа GET.")
    primary_language: Language = Field(
        description="Код основного языка. Укажите его также в списке languages.",
        examples=["ru"],
    )
    languages: tuple[Language, ...] = Field(
        min_length=1,
        description="Полный список рабочих языков.",
        examples=[["ru", "en"]],
    )

    @model_validator(mode="after")
    def validate_languages(self) -> "LanguageSettingsInput":
        if (
            len(set(self.languages)) != len(self.languages)
            or self.primary_language not in self.languages
        ):
            raise ValueError("Выберите основной язык и укажите языки без повторов")
        return self


async def read_language_settings(
    session: AsyncSession, *, lock: bool = False
) -> LanguageSettingsView:
    settings = await session.get_one(
        EditorialLanguageSettings,
        True,
        with_for_update={"read": True} if lock else None,
        populate_existing=lock,
    )
    return _view(settings)


def _view(settings: EditorialLanguageSettings) -> LanguageSettingsView:
    languages = tuple(Language(tag) for tag in settings.languages)
    return LanguageSettingsView(
        version=settings.version, primary_language=languages[0], languages=languages
    )


async def set_language_settings(
    session: AsyncSession, principal: Principal, data: LanguageSettingsInput
) -> LanguageSettingsView:
    authorize(principal, Action.MANAGE_LANGUAGES)
    settings = await session.get_one(
        EditorialLanguageSettings, True, with_for_update=True, populate_existing=True
    )
    if settings.version != data.expected_version:
        raise HTTPException(409, "Языки редакции изменились. Откройте настройки повторно.")
    primary = data.primary_language
    languages = [primary, *(item for item in data.languages if item != primary)]
    if languages == settings.languages:
        return _view(settings)
    added = set(languages) - set(settings.languages)
    if added:
        platforms = await session.scalars(select(Platform.id).where(Platform.deleted_at.is_(None)))
        destinations = [
            {"id": uuid4(), "platform_id": identifier, "language": language, "enabled": False}
            for identifier in platforms
            for language in sorted(added)
        ]
        if destinations:
            await session.execute(
                insert(Destination).on_conflict_do_nothing(
                    constraint="uq_publication_destination_language"
                ),
                destinations,
            )
    settings.languages = list(map(str, languages))
    settings.version += 1
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=principal.actor_id,
        action="editorial.languages_updated",
        now=utc_now(),
    )
    return _view(settings)


def build_language_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/content/languages", tags=["languages"])

    @router.get("", summary="Получить языки редакции")
    async def read(request: Request, bearer: BearerCredentials) -> LanguageSettingsView:
        async with sessions.begin() as session:
            await require_api_session(session, request, bearer, now=utc_now(), mutation=False)
            return await read_language_settings(session)

    @router.put(
        "",
        summary="Изменить языки редакции",
        responses={409: {"description": "Настройки изменились. Получите текущую версию."}},
    )
    async def save(
        request: Request, bearer: BearerCredentials, data: LanguageSettingsInput
    ) -> LanguageSettingsView:
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, now=utc_now(), mutation=True
            )
            try:
                return await set_language_settings(session, principal, data)
            except AuthorizationError as error:
                raise HTTPException(403, str(error)) from None

    return router
