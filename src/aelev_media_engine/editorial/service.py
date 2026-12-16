import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.fact_check_jobs import enqueue_fact_check
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.language_tags import LEGACY_LANGUAGES
from aelev_media_engine.editorial.material_policy import material_audiences, release_languages
from aelev_media_engine.editorial.material_probe import inspect_material
from aelev_media_engine.editorial.models import (
    Draft,
    DraftReviewSession,
    DraftRevision,
    Language,
    MaterialKind,
    MaterialLanguage,
)
from aelev_media_engine.editorial.post_history import published_link_before_removal
from aelev_media_engine.editorial.removal import discard_locked_drafts, unconfirmed_delivery
from aelev_media_engine.editorial.translation_jobs import TranslationJob
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.publication.freshness import EXTERNAL_LIFETIME, expired_unpublished
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    OwnReleaseRequest,
    PublicationApproval,
    PublicationSchedule,
)
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    permits,
    record_audit,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.sources.schemas import WebURL
from aelev_media_engine.sources.service import draft_source_removed

MAX_DRAFT_TEXT = 100_000
MAX_DRAFT_TITLE = 300
MAX_READER_IMPACT = 2_000
_SOURCE_URL = TypeAdapter(cast(type[str], WebURL))


@dataclass(frozen=True)
class ExternalMaterial:
    article_url: str | None = None
    language: MaterialLanguage | None = None
    release_languages: tuple[Language, ...] | None = None


@dataclass(frozen=True)
class DraftOrigin:
    kind: MaterialKind
    source_revision_id: UUID | None = None
    source_url: str | None = None
    source_name: str | None = None
    published_at: datetime | None = None
    reader_impact: str | None = None
    attribution: str | None = None
    material: ExternalMaterial = ExternalMaterial()


class DraftConflict(ValueError):
    pass


class DraftNotFound(LookupError):
    pass


def _checked_text(value: str, limit: int, error: str) -> str:
    if not value.strip() or len(value) > limit or "\x00" in value:
        raise DraftConflict(error)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise DraftConflict(error) from None
    return value


def _language(value: Language) -> Language:
    try:
        return Language(value)
    except ValueError:
        raise DraftConflict("Укажите поддерживаемый язык черновика") from None


def _normal_origin(origin: DraftOrigin) -> DraftOrigin:
    try:
        kind = MaterialKind(origin.kind)
        url = (
            _SOURCE_URL.validate_python(origin.source_url, strict=True)
            if origin.source_url
            else None
        )
        published = as_utc(origin.published_at) if origin.published_at is not None else None
    except ValidationError:
        raise DraftConflict("Укажите корректную ссылку на источник") from None
    except (ValueError, OverflowError):
        raise DraftConflict("Укажите вид материала и дату источника с часовым поясом") from None
    if origin.source_url is not None:
        url = _checked_text(url or "", 2048, "Укажите корректную ссылку на источник")
    source_name = (
        _checked_text(origin.source_name.strip(), 300, "Некорректное название источника")
        if origin.source_name is not None
        else None
    )
    impact = (
        _checked_text(
            origin.reader_impact.strip(), MAX_READER_IMPACT, "Укажите результат для читателя"
        )
        if origin.reader_impact is not None
        else None
    )
    if origin.attribution not in {None, "link", "forward"}:
        raise DraftConflict("Неизвестный способ атрибуции источника")
    material = _normal_material(origin.material)
    if kind is not MaterialKind.EXTERNAL and material != ExternalMaterial():
        raise DraftConflict("Язык статьи и ссылка на неё относятся к внешнему материалу")
    if kind is MaterialKind.OWN and any(
        item is not None
        for item in (
            origin.source_revision_id,
            url,
            source_name,
            published,
            impact,
            origin.attribution,
        )
    ):
        raise DraftConflict("У собственного поста указывается только авторский текст")
    if kind is MaterialKind.DEVELOPMENT:
        if (
            origin.source_revision_id is None
            or impact is None
            or not any(character.isalnum() for character in impact)
        ):
            raise DraftConflict("Для новости разработки нужны ревизия и результат для читателя")
        if origin.attribution is not None:
            raise DraftConflict("Атрибуция выбирается для внешнего материала")
    if kind is MaterialKind.EXTERNAL:
        if impact is not None:
            raise DraftConflict("Результат для читателя указывается в новости разработки")
        if origin.source_revision_id is None:
            if url is None:
                raise DraftConflict("Укажите ссылку на внешний источник")
            if origin.attribution == "forward":
                raise DraftConflict("Для пересылки нужна подтверждённая ревизия источника")
    return replace(
        origin,
        kind=kind,
        source_url=url,
        source_name=source_name,
        published_at=published,
        reader_impact=impact,
        material=material,
    )


def _normal_material(material: ExternalMaterial) -> ExternalMaterial:
    url = material.article_url
    if url is not None:
        try:
            url = _SOURCE_URL.validate_python(url, strict=True)
        except ValidationError:
            raise DraftConflict("Укажите корректную ссылку на статью") from None
        if not url.startswith("https://"):
            raise DraftConflict("Укажите HTTPS-ссылку на статью")
    selected = material.release_languages
    if selected is not None:
        if not selected or len(set(selected)) != len(selected):
            raise DraftConflict("Укажите языки выпуска без повторов")
        legacy = tuple(language for language in LEGACY_LANGUAGES if language in selected)
        selected = (*legacy, *sorted(set(selected) - set(legacy)))
    return replace(material, article_url=url, release_languages=selected)


async def _resolve_material(
    source_url: str, material: ExternalMaterial, working_languages: tuple[Language, ...]
) -> ExternalMaterial:
    article_url, language = await inspect_material(
        source_url, material.article_url, language=material.language
    )
    if material.release_languages is not None and not set(material.release_languages).issubset(
        material_audiences(language, working_languages)
    ):
        raise DraftConflict("Языки выпуска должны соответствовать языку внешнего материала")
    return replace(material, article_url=article_url, language=language)


def external_expires_at(
    kind: MaterialKind, published_at: datetime | None, *, requeued_at: datetime | None = None
) -> datetime | None:
    if kind is not MaterialKind.EXTERNAL or published_at is None:
        return None
    maximum = datetime.max.replace(tzinfo=UTC)
    return min(as_utc(requeued_at or published_at), maximum - EXTERNAL_LIFETIME) + EXTERNAL_LIFETIME


def check_external_freshness(
    kind: MaterialKind,
    published_at: datetime | None,
    now: datetime,
    *,
    requeued_at: datetime | None = None,
) -> None:
    expires_at = external_expires_at(kind, published_at, requeued_at=requeued_at)
    if expires_at is not None and expires_at <= as_utc(now):
        raise DraftConflict("Срок актуальности внешнего материала истёк")


async def _resolve_origin(
    session: AsyncSession,
    origin: DraftOrigin,
    *,
    now: datetime,
    preparation_job_id: UUID | None = None,
) -> DraftOrigin:
    if origin.source_revision_id is None:
        check_external_freshness(origin.kind, origin.published_at, now)
        return origin

    from aelev_media_engine.sources.editorial import get_editorial_source_for_draft

    source = await get_editorial_source_for_draft(
        session, origin.source_revision_id, preparation_job_id=preparation_job_id
    )
    if source.kind != origin.kind.value:
        raise DraftConflict("Вид материала отличается от вида источника")
    published = as_utc(source.published_at) if source.published_at is not None else None
    if any(
        supplied is not None and supplied != verified
        for supplied, verified in (
            (origin.source_url, source.url),
            (origin.source_name, source.source_name),
            (origin.published_at, published),
        )
    ):
        raise DraftConflict("Происхождение отличается от проверенной ревизии источника")
    if origin.attribution == "forward" and not source.can_forward:
        raise DraftConflict("Пересылка этой ревизии источника недоступна")
    return replace(
        origin, source_url=source.url, source_name=source.source_name, published_at=published
    )


def _fingerprint(
    language: Language | None, text: str, origin: DraftOrigin, title: str | None
) -> bytes:
    if origin.source_revision_id is not None:
        return _source_fingerprint(
            language,
            text,
            origin.source_revision_id,
            origin.reader_impact,
            origin.attribution,
            title,
            origin.material,
        )
    request = [
        str(language) if language is not None else None,
        text,
        origin.kind.value,
        origin.source_url,
        origin.source_name,
        origin.published_at.isoformat() if origin.published_at is not None else None,
        origin.reader_impact,
        origin.attribution,
    ]
    return _hash_request(request, title, origin.material)


def _source_fingerprint(
    language: Language | None,
    text: str,
    revision_id: UUID,
    reader_impact: str | None,
    attribution: str | None,
    title: str | None,
    material: ExternalMaterial = ExternalMaterial(),
) -> bytes:
    return _hash_request(
        [
            "source",
            str(language) if language is not None else None,
            text,
            str(revision_id),
            reader_impact,
            attribution or "link",
        ],
        title,
        material,
    )


def _hash_request(
    request: list[str | None], title: str | None, material: ExternalMaterial
) -> bytes:
    # Запросы без заголовка сохраняют отпечаток прежней версии API.
    payload: list[object] = list(request)
    if title is not None:
        payload.append(title)
    if material != ExternalMaterial():
        payload.append((material.article_url, material.language, material.release_languages))
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).digest()


def _draft_title(title: str | None) -> str | None:
    if title is None:
        return None
    return _checked_text(title.strip(), MAX_DRAFT_TITLE, "Некорректный заголовок черновика")


def compose_draft_text(text: str, impact: str | None = None) -> str:
    error = "Некорректный текст черновика"
    text = _checked_text(text, MAX_DRAFT_TEXT, error)
    if impact is not None and impact not in text:
        return _checked_text(f"{text.rstrip()}\n\n{impact}", MAX_DRAFT_TEXT, error)
    return text


async def _existing_draft(
    session: AsyncSession, owner_id: UUID, request_id: UUID, fingerprint: bytes
) -> Draft | None:
    results = await session.scalars(
        select(Draft)
        .where(Draft.owner_id == owner_id, Draft.request_id == request_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    draft = results.one_or_none()
    if draft is not None and draft.deleted_at is not None:
        raise DraftConflict("Черновик из этого запроса уже удалён")
    if draft is not None and draft.request_fingerprint != fingerprint:
        raise DraftConflict("Идентификатор операции уже использован для другого черновика")
    return draft


async def replay_sourced_draft(
    session: AsyncSession,
    principal: Principal,
    *,
    request_id: UUID,
    language: Language,
    text: str,
    revision_id: UUID,
    reader_impact: str | None,
    attribution: str,
    title: str | None = None,
    material: ExternalMaterial = ExternalMaterial(),
) -> Draft | None:
    authorize(principal, Action.PROCESS_INBOX)
    if material.release_languages is not None:
        authorize(principal, Action.MANAGE_PUBLICATIONS)
    text = compose_draft_text(text)
    impact = (
        _checked_text(reader_impact.strip(), MAX_READER_IMPACT, "Укажите результат для читателя")
        if reader_impact is not None
        else None
    )
    return await _existing_draft(
        session,
        principal.actor_id,
        request_id,
        _source_fingerprint(
            language,
            text,
            revision_id,
            impact,
            attribution,
            _draft_title(title),
            _normal_material(material),
        ),
    )


async def create_draft(
    session: AsyncSession,
    principal: Principal,
    *,
    language: Language | None,
    text: str,
    origin: DraftOrigin,
    request_id: UUID,
    title: str | None = None,
    image_storage: ImageStorage | None = None,
    author_approved: bool = False,
    _material_verified: bool = False,
    _preparation_job_id: UUID | None = None,
    _working_languages: tuple[Language, ...] | None = None,
) -> Draft:
    action = Action.CREATE_CONTENT if origin.kind is MaterialKind.OWN else Action.PROCESS_INBOX
    authorize(principal, action)
    if origin.material.release_languages is not None:
        authorize(principal, Action.MANAGE_PUBLICATIONS)
    if origin.kind is not MaterialKind.OWN and author_approved:
        raise DraftConflict("Этот режим проверки фактов доступен для собственного поста")
    working_languages = _working_languages or (await read_language_settings(session)).languages
    requested_language = _language(language) if language is not None else None
    language = requested_language or working_languages[0]
    origin = _normal_origin(origin)
    text = compose_draft_text(text)
    title = _draft_title(title)
    fingerprint = _fingerprint(requested_language, text, origin, title)
    if author_approved:
        fingerprint = sha256(fingerprint + b":author-approved").digest()
    existing = await _existing_draft(session, principal.actor_id, request_id, fingerprint)
    if existing is not None:
        return existing
    if language not in working_languages:
        raise DraftConflict("Добавьте язык текста в настройки редакции")

    now = utc_now()
    origin = await _resolve_origin(session, origin, now=now, preparation_job_id=_preparation_job_id)
    material = origin.material
    if (
        origin.kind is MaterialKind.EXTERNAL
        and origin.source_url is not None
        and not _material_verified
    ):
        material = await _resolve_material(origin.source_url, material, working_languages)
    original = compose_draft_text(text, origin.reader_impact)
    records = await session.scalars(
        insert(Draft)
        .values(
            id=uuid4(),
            owner_id=principal.actor_id,
            kind=origin.kind,
            language=language,
            version=1,
            author_approved=author_approved,
            source_revision_id=origin.source_revision_id,
            source_url=origin.source_url,
            article_url=material.article_url,
            material_language=material.language,
            working_languages=list(working_languages),
            release_languages=(
                [language.value for language in material.release_languages]
                if material.release_languages is not None
                else None
            ),
            source_name=origin.source_name,
            published_at=origin.published_at,
            reader_impact=origin.reader_impact,
            attribution=origin.attribution,
            request_id=request_id,
            request_fingerprint=fingerprint,
            created_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_editorial_drafts_request")
        .returning(Draft)
    )
    draft = records.one_or_none()
    if draft is None:
        existing = await _existing_draft(session, principal.actor_id, request_id, fingerprint)
        if existing is None:
            raise DraftConflict("Состояние черновика изменилось. Повторите запрос.")
        return existing

    revision = DraftRevision(
        id=uuid4(),
        draft_id=draft.id,
        number=1,
        language=language,
        title=title,
        text=original,
        author_id=principal.actor_id,
        created_at=now,
    )
    session.add(revision)
    await session.flush()
    if origin.kind is MaterialKind.DEVELOPMENT:
        from aelev_media_engine.editorial.development_cover import attach_current_cover

        await attach_current_cover(session, draft)
    await enqueue_fact_check(session, draft, revision)
    if origin.kind is MaterialKind.EXTERNAL and image_storage is not None:
        from aelev_media_engine.editorial.original_photo import attach_initial_original_photo

        await attach_initial_original_photo(
            session, image_storage, draft, actor_id=principal.actor_id
        )
    return draft


async def _authorized_draft(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    action: Action,
    *,
    lock: bool = True,
    exclusive: bool = False,
) -> Draft:
    statement = select(Draft).where(Draft.id == draft_id, Draft.deleted_at.is_(None))
    if lock:
        statement = statement.with_for_update(read=action is Action.READ_CONTENT and not exclusive)
    results = await session.scalars(statement.execution_options(populate_existing=True))
    draft = results.one_or_none()
    if draft is None:
        raise DraftNotFound("Черновик не найден")
    if action is Action.EDIT_CONTENT:
        if not await can_edit_draft(session, principal, draft):
            raise AuthorizationError("Недостаточно полномочий для правки черновика")
    else:
        authorize(principal, action)
    return draft


async def can_edit_draft(session: AsyncSession, principal: Principal, draft: Draft) -> bool:
    if permits(principal, Action.EDIT_CONTENT):
        return True
    return (
        permits(principal, Action.PROCESS_INBOX)
        and draft.kind is not MaterialKind.OWN
        and draft.editor_requested_at is None
        and await session.get(PublicationSchedule, draft.id) is None
    )


async def get_draft(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, lock: bool = True
) -> Draft:
    return await _authorized_draft(session, principal, draft_id, Action.READ_CONTENT, lock=lock)


async def get_draft_for_edit(session: AsyncSession, principal: Principal, draft_id: UUID) -> Draft:
    return await get_draft_for_change(session, principal, draft_id, Action.EDIT_CONTENT)


async def ensure_draft_review_available(
    session: AsyncSession, principal: Principal, draft_id: UUID
) -> None:
    """Проверить сеанс после получения исключительной блокировки черновика."""
    reviewer = await session.scalar(
        select(Actor.login)
        .join(DraftReviewSession, DraftReviewSession.actor_id == Actor.id)
        .where(
            DraftReviewSession.draft_id == draft_id,
            DraftReviewSession.actor_id != principal.actor_id,
            DraftReviewSession.expires_at > utc_now(),
        )
    )
    if reviewer is not None:
        raise DraftConflict(f"Черновик в работе у {reviewer}.")


async def get_draft_for_change(
    session: AsyncSession, principal: Principal, draft_id: UUID, action: Action
) -> Draft:
    draft = await _authorized_draft(session, principal, draft_id, action, exclusive=True)
    if draft.archived_at is not None:
        raise DraftConflict("Пост находится в архиве")
    await ensure_draft_review_available(session, principal, draft.id)
    return draft


async def _current_own_request(
    session: AsyncSession, draft: Draft, request: OwnReleaseRequest
) -> bool:
    from aelev_media_engine.editorial.review import current_translation_approval
    from aelev_media_engine.publication.own_release import release_signature

    return (
        request.approval_id is None
        and draft.archived_at is None
        and await current_translation_approval(session, draft, request.original_review_id)
        and request.signature == await release_signature(session, draft, request.original_review_id)
    )


def _current_approval_time() -> ColumnElement[datetime]:
    # Для списка черновиков и удаления используем одно условие согласования текущей версии.
    return (
        select(PublicationApproval.created_at)
        .join(PublicationSchedule, PublicationSchedule.approval_id == PublicationApproval.id)
        .where(
            PublicationSchedule.draft_id == Draft.id,
            PublicationApproval.draft_id == Draft.id,
            PublicationApproval.draft_version == Draft.version,
            PublicationApproval.editor_active(),
        )
        .correlate(Draft)
        .scalar_subquery()
    )


@dataclass(frozen=True)
class DraftReleaseState:
    has_release_approval: bool
    deletion_blocker: str | None


async def draft_release_states(
    session: AsyncSession, drafts: list[Draft]
) -> dict[UUID, DraftReleaseState]:
    if not drafts:
        return {}
    by_id = {draft.id: draft for draft in drafts}
    rows = await session.execute(
        select(
            Draft.id,
            PublicationSchedule.approval_id,
            OwnReleaseRequest,
            _current_approval_time(),
            unconfirmed_delivery(),
        )
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .outerjoin(OwnReleaseRequest, OwnReleaseRequest.draft_id == Draft.id)
        .where(Draft.id.in_(by_id.keys()))
    )
    states = {}
    for draft_id, approval, request, current, unconfirmed in rows.tuples():
        pending = request is not None and await _current_own_request(
            session, by_id[draft_id], request
        )
        blocker = None
        if current is not None or pending:
            blocker = "Пост уже передан на выпуск"
        elif unconfirmed:
            blocker = "Дождитесь подтверждения отправки предыдущей версии в медиаплане."
        # Запись в расписании прежней версии ограничивает архивирование и передачу редактору.
        states[draft_id] = DraftReleaseState(approval is not None or pending, blocker)
    return states


async def delete_draft(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, version: int
) -> None:
    authorize(principal, Action.CREATE_CONTENT)
    draft = await session.get(Draft, draft_id, with_for_update=True, populate_existing=True)
    if draft is None:
        raise DraftNotFound("Черновик не найден")
    if draft.deleted_at is not None:
        if version == draft.version - 1:
            return
        raise DraftNotFound("Черновик не найден")
    await ensure_draft_review_available(session, principal, draft_id)
    if draft.version != version:
        raise DraftConflict("Черновик изменился. Откройте его заново перед удалением.")
    state = (await draft_release_states(session, [draft]))[draft_id]
    if state.deletion_blocker:
        raise DraftConflict(state.deletion_blocker)
    await discard_locked_drafts(session, principal, {draft_id}, utc_now())


async def request_editor_review(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, version: int
) -> Draft:
    draft = await get_draft_for_change(session, principal, draft_id, Action.PROCESS_INBOX)
    if draft.version != version:
        raise DraftConflict("Черновик изменился. Откройте актуальную карточку.")
    if (
        draft.kind is MaterialKind.OWN
        or await session.get(PublicationSchedule, draft.id) is not None
    ):
        raise DraftConflict("Передать можно черновик из входящих материалов до выпуска")
    if draft.editor_requested_at is None:
        draft.editor_requested_at = utc_now()
        await session.execute(
            delete(DraftReviewSession).where(DraftReviewSession.draft_id == draft.id)
        )
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft.id,
            action="draft.editor_requested",
            now=draft.editor_requested_at,
        )
    return draft


def _page(limit: int, offset: int) -> None:
    if not 1 <= limit <= 100 or not 0 <= offset <= 2_147_483_647:
        raise DraftConflict("Некорректные параметры страницы")


async def list_drafts(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int,
    offset: int = 0,
    search: str | None = None,
    source_group: Literal["internal", "external", "own"] | None = None,
    release_approved: bool | None = None,
    archived: bool = False,
    report_total: ReportTotal | None = None,
) -> list[tuple[Draft, str | None]]:
    _page(limit, offset)
    statement = select(Draft).where(
        Draft.deleted_at.is_(None),
        Draft.archived_at.is_not(None) if archived else Draft.archived_at.is_(None),
    )
    authorize(principal, Action.READ_CONTENT)
    if not archived and source_group != "own":
        statement = statement.where(~draft_source_removed())
        if source_group != "internal":
            statement = statement.where(~published_link_before_removal())
    if source_group == "external":
        statement = statement.where(Draft.kind == MaterialKind.EXTERNAL)
    elif source_group == "internal":
        statement = statement.where(Draft.kind == MaterialKind.DEVELOPMENT)
    elif source_group == "own":
        statement = statement.where(Draft.kind == MaterialKind.OWN)
    order = Draft.archived_at.desc() if archived else Draft.created_at.desc()
    check_pending = (
        release_approved is not None
        and not archived
        and source_group in (None, "own")
        and await session.scalar(
            select(
                select(OwnReleaseRequest.draft_id)
                .where(OwnReleaseRequest.approval_id.is_(None))
                .exists()
            )
        )
    )
    if release_approved is not None:
        approved_at = _current_approval_time()
        release_time: ColumnElement[datetime] = approved_at
        if check_pending:
            statement = statement.outerjoin(
                OwnReleaseRequest,
                (OwnReleaseRequest.draft_id == Draft.id) & OwnReleaseRequest.approval_id.is_(None),
            )
            release_time = func.coalesce(approved_at, OwnReleaseRequest.checked_at)
        if release_approved:
            statement = statement.where(release_time.is_not(None))
            order = release_time.desc()
            if source_group == "external":
                expired_release = (
                    select(PublicationSchedule.draft_id)
                    .outerjoin(
                        ExternalPublicationPlan,
                        ExternalPublicationPlan.draft_id == PublicationSchedule.draft_id,
                    )
                    .where(
                        PublicationSchedule.draft_id == Draft.id,
                        expired_unpublished(utc_now(), ranked=True),
                    )
                    .correlate(Draft)
                    .exists()
                )
                statement = statement.where(~expired_release)
        else:
            statement = statement.where(approved_at.is_(None))
    if not archived and release_approved is not True:
        statement = statement.order_by(Draft.editor_requested_at.desc().nulls_last())
    if search:
        title = (
            select(DraftRevision.title)
            .where(DraftRevision.draft_id == Draft.id, DraftRevision.language == Draft.language)
            .order_by(DraftRevision.number.desc())
            .limit(1)
            .correlate(Draft)
            .scalar_subquery()
        )
        statement = statement.where(
            title.collate("pg_unicode_fast").icontains(search, autoescape=True)
        )
    if report_total:
        # Состояние заявки зависит от текущей версии текста и согласования переводов.
        if check_pending:
            total = await count_rows(session, statement.where(OwnReleaseRequest.draft_id.is_(None)))
            pending = await session.execute(
                statement.add_columns(OwnReleaseRequest).where(
                    OwnReleaseRequest.draft_id.is_not(None)
                )
            )
            for draft, request in pending.tuples():
                if await _current_own_request(session, draft, request) == release_approved:
                    total += 1
        else:
            total = await count_rows(session, statement)
        report_total(total)
    statement = (
        statement.order_by(order, Draft.id.desc())
        .with_for_update(read=True, of=Draft)
        .execution_options(populate_existing=True)
    )
    if check_pending:
        # Проверяем заявку до учёта смещения. После ручной правки она может устареть.
        rows = await session.stream(
            statement.add_columns(OwnReleaseRequest).execution_options(yield_per=limit)
        )
        drafts = []
        try:
            async for draft, request in rows.tuples():
                if (
                    request is not None
                    and await _current_own_request(session, draft, request) != release_approved
                ):
                    continue
                if offset:
                    offset -= 1
                    continue
                drafts.append(draft)
                if len(drafts) == limit:
                    break
        finally:
            await rows.close()
    else:
        drafts = list(await session.scalars(statement.limit(limit).offset(offset)))
    # Прочитать заголовки после захвата замков страницы черновиков.
    by_draft_id = await current_original_titles(session, {draft.id for draft in drafts})
    return [(draft, by_draft_id.get(draft.id)) for draft in drafts]


async def current_original_titles(
    session: AsyncSession, draft_ids: set[UUID]
) -> dict[UUID, str | None]:
    if not draft_ids:
        return {}
    titles = await session.execute(
        select(DraftRevision.draft_id, DraftRevision.title)
        .join(Draft, Draft.id == DraftRevision.draft_id)
        .where(
            DraftRevision.draft_id.in_(draft_ids),
            DraftRevision.language == Draft.language,
        )
        .distinct(DraftRevision.draft_id)
        .order_by(DraftRevision.draft_id, DraftRevision.number.desc())
    )
    return {draft_id: title for draft_id, title in titles}


async def _current_revision(
    session: AsyncSession, draft_id: UUID, language: Language
) -> DraftRevision | None:
    records = await session.scalars(
        select(DraftRevision)
        .where(DraftRevision.draft_id == draft_id, DraftRevision.language == language)
        .order_by(DraftRevision.number.desc())
        .limit(1)
    )
    return records.one_or_none()


async def edit_draft(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_version: int,
    language: Language,
    text: str,
    title: str | None = None,
    replace_title: bool = False,
) -> Draft:
    draft = await get_draft_for_edit(session, principal, draft_id)
    if type(expected_version) is not int or draft.version != expected_version:
        raise DraftConflict("Черновик уже изменился. Обновите версию и повторите запрос.")
    language = _language(language)
    original = await _current_revision(session, draft_id, draft.language)
    if original is None:
        raise DraftConflict("Отсутствует исходная ревизия черновика")
    is_original = language == draft.language
    if not is_original:
        authorize(principal, Action.EDIT_CONTENT)
    if not is_original and language not in release_languages(draft):
        raise DraftConflict("Этот язык не входит в выпуск материала")
    previous = original if is_original else await _current_revision(session, draft_id, language)
    updated_text = compose_draft_text(text)
    if title is not None or replace_title:
        title = _draft_title(title)
    elif previous is not None and previous.original_revision_id in (None, original.id):
        title = previous.title
    if not is_original and original.title is not None and title is None:
        raise DraftConflict("Добавьте заголовок перевода")
    revision = DraftRevision(
        id=uuid4(),
        draft_id=draft_id,
        language=language,
        number=1 if previous is None else previous.number + 1,
        title=title,
        text=updated_text,
        original_revision_id=None if is_original else original.id,
        author_id=principal.actor_id,
        created_at=utc_now(),
    )
    session.add(revision)
    draft.version += 1
    await session.flush()
    await enqueue_fact_check(session, draft, revision)
    if is_original and draft.kind is MaterialKind.EXTERNAL and draft.source_revision_id:
        from aelev_media_engine.editorial.review import approved_source
        from aelev_media_engine.editorial.translation_jobs import enqueue_translations

        if await approved_source(session, draft):
            await enqueue_translations(
                session,
                draft,
                revision,
                await current_revisions(session, draft.id),
                approval_id=draft.source_revision_id,
                now=utc_now(),
            )
    return draft


async def configure_material(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_version: int,
    material: ExternalMaterial,
) -> Draft:
    authorize(principal, Action.MANAGE_SOURCES)
    draft = await get_draft_for_edit(session, principal, draft_id)
    if draft.version != expected_version:
        raise DraftConflict("Черновик уже изменился. Обновите версию и повторите запрос.")
    if draft.kind is not MaterialKind.EXTERNAL or draft.source_url is None:
        raise DraftConflict("Языки материала задаются для внешнего черновика")
    material = await _resolve_material(
        draft.source_url,
        _normal_material(material),
        tuple(Language(tag) for tag in draft.working_languages),
    )
    selected = (
        [language.value for language in material.release_languages]
        if material.release_languages is not None
        else None
    )
    if (draft.article_url, draft.material_language, draft.release_languages) == (
        material.article_url,
        material.language,
        selected,
    ):
        return draft
    original = await _current_revision(session, draft.id, draft.language)
    if original is None:
        raise DraftConflict("Отсутствует исходная ревизия черновика")
    draft.article_url = material.article_url
    draft.material_language = material.language
    draft.release_languages = selected
    await session.flush()
    return await edit_draft(
        session,
        principal,
        draft.id,
        expected_version=expected_version,
        language=draft.language,
        text=original.text,
        title=original.title,
    )


async def save_generated_translation(
    session: AsyncSession,
    job: TranslationJob,
    *,
    author_id: UUID,
    text: str,
    job_id: UUID,
    provider: str,
    title: str | None = None,
) -> None:
    """Сохранить результат после повторной проверки под блокировкой черновика."""
    draft = await session.get(Draft, job.draft_id)
    if draft is None:
        raise DraftNotFound("Черновик не найден")
    previous = await _current_revision(session, draft.id, job.target_language)
    revision = DraftRevision(
        id=uuid4(),
        draft_id=draft.id,
        language=job.target_language,
        number=1 if previous is None else previous.number + 1,
        title=_draft_title(title),
        text=compose_draft_text(text),
        original_revision_id=job.original_revision_id,
        translation_job_id=job_id,
        translation_provider=_checked_text(provider, 80, "Некорректное имя поставщика"),
        author_id=author_id,
        created_at=utc_now(),
    )
    session.add(revision)
    draft.version += 1
    await session.flush()
    await enqueue_fact_check(session, draft, revision)


async def current_revisions(session: AsyncSession, draft_id: UUID) -> list[DraftRevision]:
    """Прочитать последние ревизии в транзакции уже проверенного черновика."""
    records = await session.scalars(
        select(DraftRevision)
        .where(DraftRevision.draft_id == draft_id)
        .distinct(DraftRevision.language)
        .order_by(DraftRevision.language, DraftRevision.number.desc())
    )
    return list(records)


@dataclass(frozen=True, slots=True)
class DraftEdit:
    created_at: datetime
    login: str


async def list_draft_edits(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    limit: int,
    offset: int = 0,
    report_total: ReportTotal | None = None,
) -> list[DraftEdit]:
    _page(limit, offset)
    await get_draft(session, principal, draft_id, lock=False)
    statement = (
        select(DraftRevision.created_at, Actor.login)
        .join(Actor, Actor.id == DraftRevision.author_id)
        .where(DraftRevision.draft_id == draft_id, DraftRevision.translation_job_id.is_(None))
        .order_by(DraftRevision.created_at.desc(), DraftRevision.id.desc())
    )
    if report_total:
        report_total(await count_rows(session, statement))
    rows = await session.execute(statement.limit(limit).offset(offset))
    return [DraftEdit(as_utc(created_at), login) for created_at, login in rows.tuples()]
