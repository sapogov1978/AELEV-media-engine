from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, null, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Exists

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.selection_models import (
    CandidateDecision,
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.security.models import Credential
from aelev_media_engine.source_adapters.runtime import SourceAdapter, source_adapters
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceKind,
    SourceOperation,
    SourceStatus,
)
from aelev_media_engine.sources.service import (
    SOURCE_CREDENTIAL_OPERATION,
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    _newer_revision_exists,
    _require_available,
    _snapshot_allows,
    connected_since,
    get_source,
    removed_revision,
    revision_drafts_deleted,
)

_EXTERNAL_LIFETIME = timedelta(days=14)
_AVAILABLE_ACCESS = (SourceAccess.PUBLIC, SourceAccess.AUTHORIZED, SourceAccess.EDITOR_PROVIDED)


@dataclass(frozen=True, slots=True)
class EditorialSource:
    id: UUID
    kind: SourceKind
    url: str
    source_name: str
    published_at: datetime | None
    expires_at: datetime | None
    can_forward: bool
    published_day: date | None = None
    selection_reason: str | None = None
    candidate_status: Literal["pending", "accepted"] | None = None
    original_title: str | None = None
    original_text: str | None = None
    article_url: str | None = None
    article_title: str | None = None
    article_text: str | None = None
    preparation_stage: str | None = None
    preparation_feedback: str | None = None


@dataclass(frozen=True, slots=True)
class EditorialSourceAccess:
    source: EditorialSource
    policy_version: int
    credential_expires_at: datetime | None


type _Metadata = tuple[Source, UUID, str, str, str, datetime | None, bool | None, dict[str, object]]


def _original_publication_date() -> ColumnElement[datetime | None]:
    observed = aliased(SourceRevision)
    # Правка сообщения сохраняет срок исходной публикации, даже если адаптер прислал новую дату.
    return (
        select(func.min(observed.published_at))
        .where(
            observed.source_id == SourceRevision.source_id,
            observed.source_external_id == SourceRevision.source_external_id,
            observed.external_id == SourceRevision.external_id,
        )
        .scalar_subquery()
    )


def _eligible_metadata(now: datetime, *, include_expired: bool = False) -> Select[_Metadata]:
    date = case(
        (Source.kind == SourceKind.EXTERNAL, _original_publication_date()),
        else_=SourceRevision.published_at,
    )
    query = (
        select(
            Source,
            SourceRevision.id,
            SourceRevision.external_id,
            SourceRevision.url,
            SourceRevision.source_name,
            date,
            SourceRevision.telegram_protected_content,
            SourceHistory.settings,
        )
        .join(SourceRevision, SourceRevision.source_id == Source.id)
        .join(
            SourceHistory,
            (SourceHistory.source_id == SourceRevision.source_id)
            & (SourceHistory.version == SourceRevision.source_version),
        )
        .where(
            Source.status == SourceStatus.ACTIVE,
            Source.access.in_(_AVAILABLE_ACCESS),
            SourceHistory.settings["status"].as_string() == SourceStatus.ACTIVE,
            SourceHistory.settings["access"].as_string().in_(_AVAILABLE_ACCESS),
            SourceHistory.settings["url"].as_string() == Source.url,
            SourceRevision.source_external_id == Source.external_id,
            SourceRevision.prepared_at.is_not(None),
            SourceRevision.deleted.is_(False),
            ~removed_revision(),
            ~_newer_revision_exists(),
        )
    )
    if not include_expired:
        query = query.where(
            (Source.kind == SourceKind.DEVELOPMENT)
            | date.is_(None)
            | (date > now - _EXTERNAL_LIFETIME)
        )
    return query.order_by(
        date.desc().nulls_last(), SourceRevision.received_at.desc(), SourceRevision.id
    )


def _screenable_observation() -> ColumnElement[bool]:
    operations = [SourceOperation.STORE.value, SourceOperation.MODEL.value]
    return and_(
        Source.kind == SourceKind.EXTERNAL,
        _original_publication_date().is_not(None),
        func.coalesce(SourceHistory.settings["permissions"].contains(operations), False),
        (SourceRevision.title.is_not(None) | SourceRevision.text.is_not(None)),
    )


def _selection_eligible(now: datetime) -> ColumnElement[bool]:
    return and_(
        _screenable_observation(),
        _original_publication_date() >= connected_since(),
        _original_publication_date() <= now,
        Source.permissions.contains([SourceOperation.STORE.value, SourceOperation.MODEL.value]),
    )


def eligible_selection_revisions(now: datetime) -> Select[tuple[UUID, int]]:
    """Прочитать идентификаторы материалов, допускающих автоматический отбор."""
    return (
        _eligible_metadata(now)
        .with_only_columns(SourceRevision.id, Source.policy_version)
        .where(
            _selection_eligible(now),
            (Source.access != SourceAccess.AUTHORIZED) | _available_credential_exists(now),
        )
        .order_by(None)
        .order_by(SourceRevision.received_at, SourceRevision.id)
    )


def _available_credential_exists(now: datetime) -> Exists:
    # Список проверяет метаданные источника и область учётной записи в одном снимке БД.
    return exists().where(
        Credential.id == Source.credential_id,
        Credential.provider == Source.adapter,
        Credential.account == Source.external_id,
        Credential.operation == SOURCE_CREDENTIAL_OPERATION,
        Credential.revoked_at.is_(None),
        (Credential.expires_at.is_(None)) | (Credential.expires_at > now),
    )


def _view(
    metadata: _Metadata, adapters: dict[str, SourceAdapter] | None = None
) -> EditorialSource | None:
    (
        source,
        revision_id,
        external_id,
        link,
        source_name,
        published_at,
        telegram_protected_content,
        snapshot,
    ) = metadata
    kind = SourceKind(source.kind)
    adapter = (source_adapters() if adapters is None else adapters).get(source.adapter)
    if kind == SourceKind.DEVELOPMENT and (
        adapter is None
        or adapter.verify_evidence is None
        or not adapter.verify_evidence(source, snapshot, link)
    ):
        return None
    expires_at = None
    if kind == SourceKind.EXTERNAL and published_at is not None:
        try:
            expires_at = published_at + _EXTERNAL_LIFETIME
        except OverflowError:
            expires_at = datetime.max.replace(tzinfo=UTC)
    zone = dict(adapter.daily_archives).get(source.external_id) if adapter else None
    return EditorialSource(
        id=revision_id,
        kind=kind,
        url=link,
        source_name=source_name,
        published_at=published_at,
        published_day=published_at.astimezone(ZoneInfo(zone)).date()
        if zone and published_at
        else None,
        expires_at=expires_at,
        can_forward=kind == SourceKind.EXTERNAL
        and telegram_protected_content is False
        and adapter is not None
        and adapter.verify_forward is not None
        and adapter.verify_forward(source, snapshot, external_id, link),
    )


def _inbox_metadata(now: datetime, *, revision_id: UUID | None = None) -> Select[_Metadata]:
    """Общие условия для списка материалов и счётчика бота."""
    query = (
        _eligible_metadata(now)
        .outerjoin(
            EditorialSelection,
            (EditorialSelection.revision_id == SourceRevision.id)
            & (EditorialSelection.policy_version == Source.policy_version),
        )
        .outerjoin(
            EditorialCandidateDecision,
            (EditorialCandidateDecision.revision_id == EditorialSelection.revision_id)
            & (EditorialCandidateDecision.policy_version == EditorialSelection.policy_version),
        )
        .where((Source.access != SourceAccess.AUTHORIZED) | _available_credential_exists(now))
    )
    if revision_id is not None:
        query = query.where(SourceRevision.id == revision_id)
    else:
        # Проверка доступа по ID не зависит от удалённых постов других редакторов.
        query = query.where(~revision_drafts_deleted())
    return query.where(
        (Source.kind == SourceKind.DEVELOPMENT)
        | (
            _selection_eligible(now)
            & EditorialSelection.topic.is_not(None)
            & (
                EditorialSelection.progress.is_(None)
                | (EditorialSelection.progress["stage"].as_string() == "pending")
                | (
                    (EditorialCandidateDecision.decision == "accepted")
                    & EditorialSelection.progress["stage"]
                    .as_string()
                    .in_(("author", "review", "needs_editor"))
                )
            )
            & ~exists().where(Draft.source_revision_id == SourceRevision.id)
            & EditorialCandidateDecision.decision.is_distinct_from("rejected")
        )
    )


async def count_pending_originals(session: AsyncSession, now: datetime) -> int:
    """Посчитать доступные оригиналы, по которым редактор ещё не принял решение."""
    query = _inbox_metadata(now).where(
        Source.kind == SourceKind.EXTERNAL,
        EditorialCandidateDecision.decision.is_(None),
    )
    return await count_rows(session, query)


@dataclass(frozen=True, slots=True)
class InboxSource:
    id: UUID
    name: str
    total: int


async def external_inbox_sources(session: AsyncSession) -> list[InboxSource]:
    """Сгруппировать видимые оригиналы до выбора страницы и источника."""
    query = (
        _inbox_metadata(utc_now())
        .where(Source.kind == SourceKind.EXTERNAL)
        .with_only_columns(Source.id, Source.display_name, func.count())
        .group_by(Source.id, Source.display_name)
        .order_by(None)
        .order_by(Source.display_name, Source.id)
    )
    return [InboxSource(*row) for row in await session.execute(query)]


async def list_editorial_sources(
    session: AsyncSession,
    *,
    limit: int,
    offset: int = 0,
    kind: SourceKind | None = None,
    source_id: UUID | None = None,
    revision_id: UUID | None = None,
    report_total: ReportTotal | None = None,
    with_original: bool = False,
) -> list[EditorialSource]:
    """Прочитать подходящие редакционные метаданные в одном снимке БД."""
    if limit <= 0 or offset < 0:
        raise SourceConflict("Некорректная страница редакционных источников")
    now = utc_now()
    automatic = _selection_eligible(now)
    can_view = Source.permissions.contains([SourceOperation.VIEW.value]) & (
        SourceHistory.settings["permissions"].contains([SourceOperation.VIEW.value])
    )
    reason = case(
        (can_view, EditorialSelection.reason),
        else_=func.concat("Материал относится к теме «", EditorialSelection.topic, "»."),
    )
    status = case(
        (EditorialSelection.topic.is_(None), None),
        (EditorialCandidateDecision.decision == "accepted", "accepted"),
        else_="pending",
    )
    query = _inbox_metadata(now, revision_id=revision_id).add_columns(
        case((automatic, reason)),
        status,
        case((automatic & can_view, SourceRevision.title)) if with_original else null(),
        case((automatic & can_view, SourceRevision.text)) if with_original else null(),
        case((automatic & can_view, EditorialSelection.progress["article_url"].as_string())),
        case((automatic & can_view, EditorialSelection.progress["article_title"].as_string()))
        if with_original
        else null(),
        case((automatic & can_view, EditorialSelection.progress["article_text"].as_string()))
        if with_original
        else null(),
        EditorialSelection.progress["stage"].as_string(),
        case((automatic & can_view, EditorialSelection.progress["feedback"].as_string())),
    )
    if kind is not None:
        query = query.where(Source.kind == kind)
    if source_id is not None:
        query = query.where(Source.id == source_id)
    # Только для внутренних источников _view дополнительно проверяет доказательство.
    if kind == SourceKind.EXTERNAL:
        if report_total:
            report_total(await count_rows(session, query))
            report_total = None
        query = query.offset(offset).limit(limit)
        offset = 0
    total = 0
    adapters = source_adapters()
    rows = (await session.stream(query)).tuples()
    sources: list[EditorialSource] = []
    try:
        async for row in rows:
            (
                *metadata,
                selection_reason,
                candidate_status,
                title,
                text,
                article,
                article_title,
                article_text,
                stage,
                feedback,
            ) = row
            item = _view(tuple(metadata), adapters)
            if item is None:
                continue
            total += 1
            if len(sources) == limit:
                continue
            if offset:
                offset -= 1
                continue
            sources.append(
                replace(
                    item,
                    selection_reason=selection_reason,
                    candidate_status=candidate_status,
                    original_title=title,
                    original_text=text,
                    article_url=article,
                    article_title=article_title,
                    article_text=article_text,
                    preparation_stage=stage,
                    preparation_feedback=feedback,
                )
            )
            if len(sources) == limit and not report_total:
                break
    finally:
        await rows.close()
    if report_total:
        report_total(total)
    return sources


async def editorial_sources_by_id(
    session: AsyncSession, revision_ids: set[UUID], *, now: datetime
) -> dict[UUID, EditorialSource]:
    if not revision_ids:
        return {}
    rows = await session.execute(
        _eligible_metadata(now, include_expired=True)
        .where(
            SourceRevision.id.in_(revision_ids),
            (Source.access != SourceAccess.AUTHORIZED) | _available_credential_exists(now),
        )
        .order_by(None)
    )
    adapters = source_adapters()
    sources: dict[UUID, EditorialSource] = {}
    for metadata in rows.tuples():
        source = _view(metadata, adapters)
        if source is not None:
            sources[source.id] = source
    return sources


async def _locked_editorial_source(
    session: AsyncSession,
    revision_id: UUID,
    *,
    operations: tuple[SourceOperation, ...] = (),
    include_expired: bool = False,
) -> EditorialSourceAccess:
    source_id = await session.scalar(
        select(SourceRevision.source_id).where(SourceRevision.id == revision_id)
    )
    if source_id is None:
        raise SourceNotFound("Ревизия источника не найдена")
    # Импорт и изменение политики берут строку источника первыми.
    source = await get_source(session, source_id, lock=True)
    credential_expires_at = None
    if source.access == SourceAccess.AUTHORIZED and source.credential_id is not None:
        credential_expires_at = await session.scalar(
            select(Credential.expires_at)
            .where(Credential.id == source.credential_id)
            .with_for_update(read=True)
        )
    now = utc_now()
    await _require_available(session, source, now)
    metadata = (
        (
            await session.execute(
                _eligible_metadata(now, include_expired=include_expired).where(
                    SourceRevision.id == revision_id
                )
            )
        )
        .tuples()
        .one_or_none()
    )
    if metadata is None:
        raise SourceConflict("Ревизия источника недоступна для редакционной работы")
    for operation in operations:
        if operation.value not in source.permissions or not _snapshot_allows(
            metadata[-1], operation
        ):
            raise SourcePermissionDenied("Операция не разрешена для этой ревизии")
    view = _view(metadata)
    if view is None:
        raise SourceConflict("Ревизия источника недоступна для редакционной работы")
    return EditorialSourceAccess(view, source.policy_version, credential_expires_at)


async def get_editorial_source(session: AsyncSession, revision_id: UUID) -> EditorialSource:
    """Проверить пригодность ревизии для редакции в транзакции вызывающей команды."""
    return (await _locked_editorial_source(session, revision_id)).source


async def require_editorial_photo_access(session: AsyncSession, revision_id: UUID) -> None:
    await _locked_editorial_source(session, revision_id, operations=(SourceOperation.STORE,))
    protected = await session.scalar(
        select(SourceRevision.telegram_protected_content).where(SourceRevision.id == revision_id)
    )
    if protected:
        raise SourcePermissionDenied("Источник ограничивает доступ к фото сообщения")


async def get_editorial_source_for_publication(
    session: AsyncSession, revision_id: UUID, *, lock: bool = True
) -> EditorialSourceAccess:
    """Проверить происхождение. Для команд закрепить версию политики."""
    if lock:
        # Для публикации срок проверяется по дате возврата конкретного поста.
        return await _locked_editorial_source(session, revision_id, include_expired=True)
    now = utc_now()
    expires_at = (
        select(Credential.expires_at).where(Credential.id == Source.credential_id).scalar_subquery()
    )
    row = (
        (
            await session.execute(
                _eligible_metadata(now, include_expired=True)
                .where(
                    SourceRevision.id == revision_id,
                    (Source.access != SourceAccess.AUTHORIZED) | _available_credential_exists(now),
                )
                .add_columns(expires_at)
                .execution_options(populate_existing=True)
            )
        )
        .tuples()
        .one_or_none()
    )
    if row is not None:
        *metadata, credential_expires_at = row
        view = _view(tuple(metadata))
        if view is not None:
            return EditorialSourceAccess(view, metadata[0].policy_version, credential_expires_at)
    raise SourceConflict("Ревизия источника недоступна для редакционной работы")


async def get_editorial_source_for_model(
    session: AsyncSession, revision_id: UUID, *, draft_id: UUID | None = None
) -> EditorialSourceAccess:
    """Продлить срок только для возвращённого поста с этой ревизией."""
    returned_at = None
    if draft_id is not None:
        from aelev_media_engine.publication.freshness import draft_requeue_time

        returned_at = await draft_requeue_time(session, draft_id, revision_id=revision_id)
    access = await _locked_editorial_source(
        session,
        revision_id,
        operations=(SourceOperation.MODEL,),
        include_expired=returned_at is not None,
    )
    if returned_at is None or access.source.kind != SourceKind.EXTERNAL:
        return access
    deadline = returned_at + _EXTERNAL_LIFETIME
    if deadline <= utc_now():
        raise SourceConflict("Срок актуальности поста истёк")
    return replace(access, source=replace(access.source, expires_at=deadline))


async def decide_external_candidate(
    session: AsyncSession,
    principal: Principal,
    revision_id: UUID,
    decision: CandidateDecision,
    *,
    brief: str | None = None,
) -> EditorialCandidateDecision:
    authorize(principal, Action.PROCESS_INBOX)
    access = await _locked_editorial_source(
        session, revision_id, operations=(SourceOperation.STORE, SourceOperation.MODEL)
    )
    key = (revision_id, access.policy_version)
    selection = await session.get(EditorialSelection, key, with_for_update=True)
    if (
        access.source.kind is not SourceKind.EXTERNAL
        or selection is None
        or selection.topic is None
    ):
        raise SourceConflict("Этот оригинал недоступен для согласования.")
    from aelev_media_engine.editorial.external_preparation import start_preparation

    previous = await session.get(EditorialCandidateDecision, key)
    if previous is not None:
        if previous.decision != decision:
            raise SourceConflict("По этой версии кандидата уже принято решение")
        if brief is not None:
            if decision != "accepted" or previous.editor_id != principal.actor_id:
                raise SourceConflict("Изменить задание может редактор, который принял оригинал.")
            if (selection.progress or {}).get("stage") != "needs_editor":
                if (selection.progress or {}).get("brief") == brief:
                    return previous
                raise SourceConflict("Сейчас новое задание не требуется.")
            await start_preparation(session, selection, brief=brief)
        return previous
    if (
        brief is not None
        or (selection.progress or {}).get("stage", "pending") != "pending"
        or not await session.scalar(
            eligible_selection_revisions(utc_now()).where(SourceRevision.id == revision_id)
        )
        or await session.scalar(select(Draft.id).where(Draft.source_revision_id == revision_id))
        or await session.scalar(
            select(EditorialCandidateDecision.revision_id).where(
                EditorialCandidateDecision.revision_id == revision_id
            )
        )
    ):
        raise SourceConflict("Материал больше не ожидает решения.")
    candidate = EditorialCandidateDecision(
        revision_id=revision_id,
        policy_version=access.policy_version,
        decision=decision,
        editor_id=principal.actor_id,
        decided_at=utc_now(),
    )
    session.add(candidate)
    if decision == "accepted":
        await start_preparation(session, selection)
    elif selection.progress is not None:
        selection.progress = {
            "stage": "rejected",
            "identity": (selection.progress or {}).get("identity"),
        }
    return candidate


async def get_editorial_source_for_draft(
    session: AsyncSession, revision_id: UUID, *, preparation_job_id: UUID | None = None
) -> EditorialSource:
    if preparation_job_id is not None:
        access = await _locked_editorial_source(
            session, revision_id, operations=(SourceOperation.STORE, SourceOperation.MODEL)
        )
        key = (revision_id, access.policy_version)
        selection = await session.get(EditorialSelection, key)
        consent = await session.get(EditorialCandidateDecision, key)
        if (
            access.source.kind != SourceKind.EXTERNAL
            or selection is None
            or selection.topic is None
            or selection.preparation_job_id != preparation_job_id
            or not selection.progress
            or selection.progress.get("stage") != "review"
            or selection.draft_id is not None
            or consent is None
            or consent.decision != "accepted"
        ):
            raise SourceConflict("Автоматическая подготовка этой записи недоступна.")
        return access.source
    access = await _locked_editorial_source(session, revision_id)
    if access.source.kind is SourceKind.EXTERNAL:
        candidates = await list_editorial_sources(
            session, limit=1, kind=SourceKind.EXTERNAL, revision_id=revision_id
        )
        if not candidates:
            raise SourceConflict("Материал недоступен в рекомендациях.")
        if candidates[0].candidate_status != "accepted":
            raise SourceConflict("Сначала согласуйте оригинал.")
        if candidates[0].preparation_stage is not None:
            raise SourceConflict("Для этого оригинала требуется литературная проверка.")
    return access.source


def reviewable_observations(now: datetime, kind: SourceKind) -> Select[tuple[UUID, str, bool]]:
    """Журнал включает старые даты. Разрешения проверяются и при сборе, и при просмотре."""
    view = Source.permissions.contains(["view"]) & SourceHistory.settings["permissions"].contains(
        ["view"]
    )
    return (
        _eligible_metadata(now, include_expired=True)
        .where(
            Source.kind == kind,
            (Source.access != SourceAccess.AUTHORIZED) | _available_credential_exists(now),
            Source.permissions.contains(["store", "model"]),
            SourceHistory.settings["permissions"].contains(["store", "model"]),
        )
        .with_only_columns(SourceRevision.id, Source.display_name, view.label("can_view"))
        .order_by(None)
    )
