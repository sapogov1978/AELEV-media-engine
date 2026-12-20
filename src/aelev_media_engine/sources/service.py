from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer
from sqlalchemy.sql.selectable import Exists

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.jobs import Lease, as_utc, enqueue, utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.security.models import Credential
from aelev_media_engine.source_adapters.contracts import revision_digest
from aelev_media_engine.source_adapters.runtime import source_adapters
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import (
    ImportedSourceRevision,
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceImportResult,
    SourceKind,
    SourceOperation,
    SourceRevisionView,
    SourceStatus,
    SourceUpdate,
)
from aelev_media_engine.worker import InvalidJobPayload

SOURCE_REVISION_KIND = "sources.prepare_revision"
SOURCE_CREDENTIAL_OPERATION = "source.read"
_DEVELOPMENT_SELECTION_LOCK = 0x4145_4C45_5653_5243
_EXTERNAL_REGISTRATION_LOCK = 0x4145_4C45_5654_454C
_TEXT_ANALYSIS = frozenset({SourceOperation.STORE, SourceOperation.MODEL})
_EDITORIAL_PERMISSIONS = _TEXT_ANALYSIS | {SourceOperation.VIEW}


class SourceNotFound(LookupError):
    pass


class SourceConflict(ValueError):
    pass


class SourcePermissionDenied(PermissionError):
    pass


def _now(value: datetime | None) -> datetime:
    return utc_now() if value is None else as_utc(value)


def _policy(source: Source) -> dict[str, object]:
    return {
        "adapter": source.adapter,
        "display_name": source.display_name,
        "url": source.url,
        "access": source.access,
        "status": source.status,
        "permissions": list(source.permissions),
        "poll_interval_seconds": source.poll_interval_seconds,
        "has_credentials": source.credential_id is not None,
    }


def _append_history(
    session: AsyncSession, source: Source, action: str, principal: Principal | None, now: datetime
) -> None:
    session.add(
        SourceHistory(
            source_id=source.id,
            version=source.policy_version,
            actor_id=principal.actor_id if principal else None,
            credential_id=source.credential_id,
            action=action,
            occurred_at=now,
            settings={**_policy(source), "unpublished_removed": True}
            if action == "archived"
            else _policy(source),
        )
    )


def _record_policy_change(
    session: AsyncSession, source: Source, action: str, principal: Principal | None, now: datetime
) -> None:
    source.policy_version += 1
    _append_history(session, source, action, principal, now)


def enable_external_analysis(
    session: AsyncSession, source: Source, now: datetime, *, cursor_is_content_hash: bool
) -> None:
    """Обновить настройки старого открытого источника под блокировкой опроса."""
    if (
        source.kind == SourceKind.EXTERNAL
        and source.status == SourceStatus.ACTIVE
        and source.access == SourceAccess.PUBLIC
        and not _EDITORIAL_PERMISSIONS.issubset(source.permissions)
    ):
        if cursor_is_content_hash and not _TEXT_ANALYSIS.issubset(source.permissions):
            # Даже неизменившийся документ нужно получить с новыми условиями обработки.
            source.cursor = None
        source.permissions = sorted(set(source.permissions) | _EDITORIAL_PERMISSIONS)
        _record_policy_change(session, source, "updated", None, now)


def _require_development_source(adapter: str, url: str) -> None:
    registered = source_adapters().get(adapter)
    if (
        registered is None
        or registered.public_development_address is None
        or not registered.public_development_address(url)
    ):
        raise SourceConflict("Для разработки нужен публичный репозиторий")


async def get_source_by_external_id(
    session: AsyncSession, adapter: str, external_id: str
) -> Source | None:
    results = await session.scalars(
        select(Source).where(Source.adapter == adapter, Source.external_id == external_id)
    )
    return results.one_or_none()


async def find_confirmed_repository(
    session: AsyncSession, owner: str, name: str, *, lock: bool = False
) -> Source | None:
    candidates = [
        and_(
            Source.adapter == adapter.key,
            func.lower(Source.url.collate("C")).startswith(
                adapter.repository_prefix(owner, name), autoescape=True
            ),
        )
        for adapter in source_adapters().values()
        if adapter.repository_prefix is not None
    ]
    if not candidates:
        return None
    rows = await session.scalars(
        select(Source)
        .where(
            Source.kind == SourceKind.DEVELOPMENT,
            Source.access == SourceAccess.PUBLIC,
            Source.status != SourceStatus.ARCHIVED,
            or_(*candidates),
        )
        .limit(2)
        .with_for_update(read=not lock)
    )
    matches = rows.all()
    return matches[0] if len(matches) == 1 else None


async def get_source(
    session: AsyncSession,
    source_id: UUID,
    *,
    lock: bool = False,
    kind: SourceKind | None = None,
) -> Source:
    statement = (
        select(Source).where(Source.id == source_id).execution_options(populate_existing=True)
    )
    if kind is not None:
        statement = statement.where(Source.kind == kind)
    if lock:
        statement = statement.with_for_update()
    source = await session.scalar(statement)
    if source is None:
        raise SourceNotFound("Источник не найден")
    return source


async def list_registered_sources(
    session: AsyncSession,
    kind: SourceKind,
    *,
    limit: int,
    offset: int,
    report_total: ReportTotal | None = None,
) -> list[Source]:
    query = select(Source).where(Source.kind == kind, Source.status != SourceStatus.ARCHIVED)
    if report_total:
        report_total(await count_rows(session, query))
    return list(
        await session.scalars(
            query.order_by(Source.created_at, Source.id).offset(offset).limit(limit)
        )
    )


async def get_registered_source(session: AsyncSession, source_id: UUID, kind: SourceKind) -> Source:
    source = await get_source(session, source_id, kind=kind)
    if source.status == SourceStatus.ARCHIVED:
        raise SourceNotFound("Источник не найден")
    return source


async def register_source(
    session: AsyncSession,
    draft: SourceDraft,
    *,
    principal: Principal | None = None,
    now: datetime | None = None,
    restore_archived: bool = False,
) -> Source:
    """Редактор или адаптер может предложить кандидат для последующего подтверждения."""
    if principal is not None:
        authorize(principal, Action.MANAGE_SOURCES)
    if draft.kind is SourceKind.DEVELOPMENT:
        _require_development_source(draft.adapter, draft.url)
    now = _now(now)
    source = await session.scalar(
        insert(Source)
        .values(
            id=uuid4(),
            adapter=draft.adapter,
            external_id=draft.external_id,
            display_name=draft.display_name,
            url=draft.url,
            kind=draft.kind.value,
            access=SourceAccess.UNVERIFIED.value,
            status=SourceStatus.CANDIDATE.value,
            permissions=[],
            poll_interval_seconds=draft.poll_interval_seconds,
            policy_version=1,
            observation_number=0,
            created_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_sources_adapter_external")
        .returning(Source)
    )
    if source is not None:
        _append_history(session, source, "registered", principal, now)
        return source
    existing = await get_source_by_external_id(session, draft.adapter, draft.external_id)
    if existing is None or existing.kind != draft.kind:
        raise SourceConflict("Подключение уже используется")
    if restore_archived and principal is not None:
        existing = await get_source(session, existing.id, lock=True)
        if existing.status == SourceStatus.ARCHIVED:
            existing.display_name = draft.display_name
            existing.url = draft.url
            existing.poll_interval_seconds = draft.poll_interval_seconds
            existing.status = SourceStatus.CANDIDATE.value
            existing.permissions = []
            _reset_source_access(existing)
            _record_policy_change(session, existing, "restored", principal, now)
    return existing


async def _require_credential(
    session: AsyncSession, source: Source, credential_id: UUID | None, now: datetime
) -> None:
    if credential_id is None:
        raise SourcePermissionDenied("Для авторизации нужна учётная запись источника")
    # Сохраняем допуск до завершения операции и ждём начатый отзыв или ротацию.
    credential = await session.scalar(
        select(Credential.id)
        .where(
            Credential.id == credential_id,
            Credential.provider == source.adapter,
            Credential.account == source.external_id,
            Credential.operation == SOURCE_CREDENTIAL_OPERATION,
            Credential.revoked_at.is_(None),
            (Credential.expires_at.is_(None)) | (Credential.expires_at > now),
        )
        .with_for_update(read=True)
    )
    if credential is None:
        raise SourcePermissionDenied("Учётная запись источника недоступна")


async def _correct_feed_adapter(
    session: AsyncSession, source: Source, draft: SourceDraft, principal: Principal
) -> None:
    # Исправляем только тип чтения того же публичного адреса под блокировкой реестра.
    if (
        source.adapter != "web"
        or draft.adapter != "rss"
        or source.url != draft.url
        or source.external_id != draft.external_id
        or source.access != SourceAccess.PUBLIC
        or source.credential_id is not None
    ):
        raise SourceConflict("Это другой источник. Добавьте его отдельной записью.")
    if await session.scalar(
        select(
            exists().where(
                Source.adapter == draft.adapter,
                (Source.external_id == draft.external_id) | (Source.url == draft.url),
            )
        )
    ):
        raise SourceConflict("Эта лента уже зарегистрирована")
    source.adapter = draft.adapter
    source.cursor = None
    source.last_read_at = None
    source.initial_completed_at = None
    source.poll_job_id = None
    _record_policy_change(session, source, "web_to_rss", principal, utc_now())


def _same_public_archive(source: Source, draft: SourceDraft) -> bool:
    if (
        source.adapter != draft.adapter
        or source.external_id != draft.external_id
        or source.access != SourceAccess.PUBLIC
        or source.url == draft.url
    ):
        return False
    adapter = source_adapters().get(source.adapter)
    if not adapter or not adapter.find_address or not adapter.daily_archives:
        return False
    current = adapter.find_address(source.url)
    return current is not None and current.url == draft.url


async def register_external_source(
    session: AsyncSession,
    draft: SourceDraft,
    principal: Principal,
    *,
    publicly_readable: bool,
    verified_title: str | None = None,
) -> Source:
    authorize(principal, Action.MANAGE_SOURCES)
    await session.execute(select(func.pg_advisory_xact_lock(_EXTERNAL_REGISTRATION_LOCK)))
    same_adapter = Source.adapter == draft.adapter
    candidate = same_adapter
    if publicly_readable and draft.adapter in {"web", "rss"}:
        candidate = same_adapter | and_(
            Source.adapter.in_(("web", "rss")), Source.status != SourceStatus.ARCHIVED
        )
    known = await session.scalar(
        select(Source)
        .where(Source.kind == SourceKind.EXTERNAL, candidate, Source.url == draft.url)
        .order_by(Source.status == SourceStatus.ARCHIVED, same_adapter.desc(), Source.created_at)
        .limit(1)
        .with_for_update()
    )
    if known is not None:
        if known.adapter != draft.adapter:
            if known.adapter == "rss":
                raise SourceConflict("Этот адрес уже подключён как лента. Проверьте ответ сайта.")
            await _correct_feed_adapter(session, known, draft, principal)
            return known
        # Сохраняем ID канала или ранее настроенного источника при повторном добавлении.
        draft = draft.model_copy(update={"external_id": known.external_id})
    else:
        known = await session.scalar(
            select(Source)
            .where(Source.adapter == draft.adapter, Source.external_id == draft.external_id)
            .with_for_update()
        )
    # Повтор добавления сохраняет остановку источника и изменения редактора.
    existing = known is not None and known.status != SourceStatus.ARCHIVED
    if known is not None and existing and _same_public_archive(known, draft):
        return known
    source = await register_source(session, draft, principal=principal, restore_archived=True)
    source = await _record_external_access(
        session,
        source,
        draft,
        principal,
        publicly_readable=publicly_readable,
        verified_title=verified_title,
    )
    if existing:
        return source
    source = await update_source(
        session,
        source.id,
        SourceUpdate(permissions=_EDITORIAL_PERMISSIONS),
        principal,
        kind=SourceKind.EXTERNAL,
    )
    if source.access == SourceAccess.PUBLIC:
        source = await set_source_enabled(
            session, source.id, True, principal, kind=SourceKind.EXTERNAL
        )
    return source


async def reconfigure_external_source(
    session: AsyncSession,
    source_id: UUID,
    address: str,
    draft: SourceDraft,
    principal: Principal,
    *,
    expected_version: int,
    publicly_readable: bool,
    verified_title: str | None = None,
) -> Source:
    authorize(principal, Action.MANAGE_SOURCES)
    await session.execute(select(func.pg_advisory_xact_lock(_EXTERNAL_REGISTRATION_LOCK)))
    source = await get_source(session, source_id, kind=SourceKind.EXTERNAL, lock=True)
    if source.status == SourceStatus.ARCHIVED:
        raise SourceNotFound("Источник не найден")
    if source.policy_version != expected_version:
        raise SourceConflict("Источник изменился во время проверки. Повторите запрос.")
    if _same_public_archive(source, draft):
        return source
    if publicly_readable and source.adapter != draft.adapter and source.url == address:
        await _correct_feed_adapter(session, source, draft, principal)
        return source
    adapter = source_adapters().get(source.adapter)
    binding_required = adapter.binding_required_after_revoke if adapter is not None else None
    recheck = binding_required is not None and source.access == SourceAccess.REVOKED
    readdress = recheck and binding_required is not None and binding_required(source.external_id)
    if source.adapter != draft.adapter or (
        source.url not in {address, draft.url} and not readdress
    ):
        raise SourceConflict("Это другой источник. Добавьте его отдельной записью.")
    if source.url != draft.url:
        known = await session.scalar(
            select(Source.id)
            .where(
                Source.kind == SourceKind.EXTERNAL,
                Source.adapter == draft.adapter,
                Source.url == draft.url,
                Source.id != source_id,
                Source.status != SourceStatus.ARCHIVED,
            )
            .limit(1)
        )
        if known is not None:
            raise SourceConflict("Этот адрес уже подключён")
    if recheck:
        # Адаптер определяет, когда источник снова требует подписанного события.
        source.url = draft.url
        if verified_title and not readdress:
            source.display_name = verified_title
        source.status = SourceStatus.CANDIDATE.value
        source.access = (
            SourceAccess.PUBLIC.value
            if publicly_readable and not readdress
            else SourceAccess.UNVERIFIED.value
        )
        source.credential_id = None
        _record_policy_change(session, source, "updated", principal, utc_now())
        return source
    return await _record_external_access(
        session,
        source,
        draft,
        principal,
        publicly_readable=publicly_readable,
        verified_title=verified_title,
    )


async def _record_external_access(
    session: AsyncSession,
    source: Source,
    draft: SourceDraft,
    principal: Principal,
    *,
    publicly_readable: bool,
    verified_title: str | None,
) -> Source:
    if not publicly_readable:
        return source
    fields: dict[str, object] = {}
    if verified_title and source.url == draft.url and source.display_name != verified_title:
        fields["display_name"] = verified_title
    adapter = source_adapters().get(source.adapter)
    if source.access != SourceAccess.AUTHORIZED and not (
        adapter is not None
        and adapter.accepts_public_probe is not None
        and not adapter.accepts_public_probe(source)
    ):
        fields.update(url=draft.url, access=SourceAccess.PUBLIC)
    if not fields:
        return source
    return await update_source(
        session,
        source.id,
        SourceUpdate.model_validate(fields),
        principal,
        kind=SourceKind.EXTERNAL,
    )


async def confirm_provider_source(
    session: AsyncSession,
    adapter: str,
    external_id: str,
    *,
    provisional_id: str | None,
    confirmed_url: str | None,
    now: datetime,
) -> Source | None:
    source = await get_source_by_external_id(session, adapter, external_id)
    if provisional_id is None or (source is not None and source.access != SourceAccess.UNVERIFIED):
        return source
    await session.execute(select(func.pg_advisory_xact_lock(_EXTERNAL_REGISTRATION_LOCK)))
    source = await get_source_by_external_id(session, adapter, external_id)
    pending = source or await get_source_by_external_id(session, adapter, provisional_id)
    if pending is None:
        return None
    source = await get_source(session, pending.id, lock=True)
    if (
        source.status != SourceStatus.CANDIDATE
        or source.access not in {SourceAccess.UNVERIFIED, SourceAccess.PUBLIC}
        or (source.access == SourceAccess.PUBLIC and source.observation_number != 0)
        or source.url != confirmed_url
    ):
        return source if source.external_id == external_id else None
    source.external_id = external_id
    source.access = SourceAccess.PUBLIC.value
    _record_policy_change(session, source, "confirmed", None, now)
    return source


async def _validate_source_access(
    session: AsyncSession,
    source: Source,
    access: SourceAccess,
    credential_id: UUID | None,
    now: datetime,
) -> None:
    if access is not SourceAccess.PUBLIC and source.kind == SourceKind.DEVELOPMENT:
        raise SourcePermissionDenied("Репозиторий разработки должен быть публичным")
    if access is SourceAccess.AUTHORIZED:
        await _require_credential(session, source, credential_id, now)
    elif credential_id is not None:
        raise SourceConflict("Связь с учётной записью доступна при авторизованном доступе")
    if access not in {SourceAccess.PUBLIC, SourceAccess.AUTHORIZED} and not (
        access is SourceAccess.EDITOR_PROVIDED and source.adapter == "manual"
    ):
        raise SourcePermissionDenied("Подтвердите права доступа к источнику")


def _reset_source_access(source: Source) -> None:
    source.access = SourceAccess.UNVERIFIED.value
    source.credential_id = None
    source.cursor = None
    source.last_read_at = None
    source.poll_job_id = None
    source.initial_completed_at = None


async def update_source(
    session: AsyncSession,
    source_id: UUID,
    update: SourceUpdate,
    principal: Principal,
    *,
    now: datetime | None = None,
    kind: SourceKind | None = None,
) -> Source:
    authorize(principal, Action.MANAGE_SOURCES)
    now = _now(now)
    source = await get_source(session, source_id, lock=True, kind=kind)
    if source.status == SourceStatus.ARCHIVED:
        raise SourceNotFound("Источник не найден")
    previous = _policy(source)
    previous_credential_id = source.credential_id
    if update.display_name is not None:
        source.display_name = update.display_name
    if update.url is not None and update.url != source.url:
        if source.kind == SourceKind.DEVELOPMENT:
            _require_development_source(source.adapter, update.url)
        source.url = update.url
        _reset_source_access(source)
        if source.status == SourceStatus.ACTIVE:
            source.status = SourceStatus.PAUSED.value
    if update.permissions is not None:
        if (
            source.kind == SourceKind.DEVELOPMENT
            and not _TEXT_ANALYSIS.issubset(source.permissions)
            and _TEXT_ANALYSIS.issubset(update.permissions)
        ):
            source.cursor = None
            source.last_read_at = None
            source.poll_job_id = None
        source.permissions = sorted(operation.value for operation in update.permissions)
    if "poll_interval_seconds" in update.model_fields_set:
        source.poll_interval_seconds = update.poll_interval_seconds
    action = "updated"
    if update.access is SourceAccess.REVOKED:
        _revoke_source_policy(source)
        action = "access_revoked"
    elif update.access is not None:
        credential = update.credential_id
        if "credential_id" not in update.model_fields_set and update.access == source.access:
            credential = source.credential_id
        await _validate_source_access(session, source, update.access, credential, now)
        source.access = update.access.value
        source.credential_id = credential
        action = "confirmed"
    if previous != _policy(source) or previous_credential_id != source.credential_id:
        _record_policy_change(session, source, action, principal, now)
    return source


async def lock_development_selection(session: AsyncSession) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(_DEVELOPMENT_SELECTION_LOCK)))


async def set_source_enabled(
    session: AsyncSession,
    source_id: UUID,
    enabled: bool,
    principal: Principal,
    *,
    kind: SourceKind,
    expected_version: int | None = None,
    now: datetime | None = None,
) -> Source:
    authorize(principal, Action.MANAGE_SOURCES)
    if enabled and kind is SourceKind.DEVELOPMENT:
        # Включение источника и начало выпуска используют общую блокировку.
        await lock_development_selection(session)
    source = await get_source(session, source_id, lock=True, kind=kind)
    if source.status == SourceStatus.ARCHIVED:
        raise SourceNotFound("Источник не найден")
    if expected_version is not None and source.policy_version != expected_version:
        raise SourceConflict("Источник изменился. Откройте карточку снова.")
    if enabled == (source.status == SourceStatus.ACTIVE):
        return source
    now = _now(now)
    if enabled:
        if source.access == SourceAccess.UNVERIFIED:
            adapter = source_adapters().get(source.adapter)
            if adapter is not None and adapter.unverified_message is not None:
                raise SourceConflict(adapter.unverified_message)
        if source.access in {SourceAccess.UNVERIFIED, SourceAccess.REVOKED}:
            raise SourceConflict("Подтвердите доступ к источнику перед включением")
        await _validate_source_access(
            session, source, SourceAccess(source.access), source.credential_id, now
        )
    source.status = SourceStatus.ACTIVE.value if enabled else SourceStatus.PAUSED.value
    _record_policy_change(session, source, "enabled" if enabled else "disabled", principal, now)
    return source


async def reconfigure_internal_source(
    session: AsyncSession,
    source_id: UUID,
    draft: SourceDraft,
    principal: Principal,
    *,
    expected_version: int | None = None,
) -> Source:
    authorize(principal, Action.MANAGE_SOURCES)
    kind = SourceKind.DEVELOPMENT
    source = await get_source(session, source_id, kind=kind, lock=True)
    if source.status == SourceStatus.ARCHIVED:
        raise SourceNotFound("Источник не найден")
    if expected_version is not None and source.policy_version != expected_version:
        raise SourceConflict("Источник изменился во время проверки. Повторите запрос.")
    if source.external_id != draft.external_id:
        raise SourceConflict("Это другой репозиторий. Добавьте его отдельным источником.")
    update = SourceUpdate(
        url=draft.url, display_name=draft.display_name, access=SourceAccess.PUBLIC
    )
    if source.access == SourceAccess.UNVERIFIED and not source.permissions:
        update = update.model_copy(update={"permissions": _EDITORIAL_PERMISSIONS})
    return await update_source(
        session,
        source_id,
        update,
        principal,
        kind=kind,
    )


def _revoke_source_policy(source: Source) -> None:
    source.access = SourceAccess.REVOKED.value
    if source.status == SourceStatus.ACTIVE:
        source.status = SourceStatus.PAUSED.value


async def revoke_source_access(
    session: AsyncSession,
    source_id: UUID,
    *,
    principal: Principal | None = None,
    now: datetime | None = None,
) -> Source:
    if principal is not None:
        authorize(principal, Action.MANAGE_SOURCES)
    source = await get_source(session, source_id, lock=True)
    if source.status == SourceStatus.ARCHIVED or source.access == SourceAccess.REVOKED:
        return source
    _revoke_source_policy(source)
    _record_policy_change(session, source, "access_revoked", principal, _now(now))
    return source


def removed_revision() -> Exists:
    """При повторном подключении не возвращаем записи из удалённой подборки."""
    history = aliased(SourceHistory)
    return exists().where(
        history.source_id == SourceRevision.source_id,
        history.version > SourceRevision.source_version,
        history.action == "archived",
        history.settings["unpublished_removed"].as_boolean().is_(True),
    )


def revision_drafts_deleted() -> ColumnElement[bool]:
    """Не возвращать ревизию в очередь после удаления её последнего рабочего поста."""
    linked = (
        select(Draft.id)
        .where(Draft.source_revision_id == SourceRevision.id)
        .correlate(SourceRevision)
    )
    return (
        linked.where(Draft.deleted_at.is_not(None)).exists()
        & ~linked.where(Draft.deleted_at.is_(None), Draft.archived_at.is_(None)).exists()
    )


def draft_source_removed() -> Exists:
    return (
        select(SourceRevision.id)
        .where(SourceRevision.id == Draft.source_revision_id, removed_revision())
        .correlate(Draft)
        .exists()
    )


async def _require_available(session: AsyncSession, source: Source, now: datetime) -> None:
    if source.status != SourceStatus.ACTIVE:
        raise SourcePermissionDenied("Источник не активен")
    if source.access == SourceAccess.AUTHORIZED:
        await _require_credential(session, source, source.credential_id, now)
    elif source.access not in {SourceAccess.PUBLIC, SourceAccess.EDITOR_PROVIDED}:
        raise SourcePermissionDenied("Доступ к источнику недоступен")


def connected_since() -> ColumnElement[datetime]:
    """Последнее подключение. Пауза, смена интервала и переименование его не меняют."""
    restored = (
        select(func.max(SourceHistory.occurred_at))
        .where(SourceHistory.source_id == Source.id, SourceHistory.action == "restored")
        .correlate(Source)
        .scalar_subquery()
    )
    since = func.coalesce(restored, Source.created_at)
    # Архив без времени публикации сравнивает календарные дни в часовом поясе издателя.
    dates = [
        (
            and_(Source.adapter == adapter.key, Source.external_id == identity),
            func.date_trunc("day", since, zone),
        )
        for adapter in source_adapters().values()
        for identity, zone in adapter.daily_archives
    ]
    return case(*dates, else_=since) if dates else since


def _check_version(source: Source, expected_version: int | None) -> None:
    if expected_version is not None and source.policy_version != expected_version:
        raise SourceConflict("Правила источника изменились с начала синхронизации")


def _newer_revision_exists() -> Exists:
    newer = aliased(SourceRevision)
    return exists().where(
        newer.source_id == SourceRevision.source_id,
        newer.external_id == SourceRevision.external_id,
        newer.observation_number > SourceRevision.observation_number,
    )


async def require_source_permission(
    session: AsyncSession,
    source_id: UUID,
    operation: SourceOperation,
    *,
    source_revision_id: UUID | None = None,
    expected_version: int | None = None,
    now: datetime | None = None,
) -> Source:
    source = await get_source(session, source_id, lock=True)
    _check_version(source, expected_version)
    await _require_available(session, source, _now(now))
    if operation.value not in source.permissions:
        raise SourcePermissionDenied("Операция не разрешена для источника")
    if source_revision_id is not None:
        snapshot = await session.scalar(
            select(SourceHistory.settings)
            .join(
                SourceRevision,
                (SourceRevision.source_id == SourceHistory.source_id)
                & (SourceRevision.source_version == SourceHistory.version),
            )
            .where(
                SourceRevision.id == source_revision_id,
                SourceRevision.source_id == source_id,
                SourceRevision.deleted.is_(False),
                ~removed_revision(),
                ~_newer_revision_exists(),
            )
        )
        if (
            snapshot is None
            or snapshot.get("url") != source.url
            or not _snapshot_allows(snapshot, operation)
        ):
            raise SourcePermissionDenied("Операция не разрешена для этой ревизии")
    return source


def _snapshot_allows(snapshot: dict[str, object] | None, operation: SourceOperation) -> bool:
    allowed = snapshot.get("permissions") if snapshot else None
    return isinstance(allowed, list) and operation.value in allowed


def _check_replay(revision: SourceRevision, event: SourceImportEvent, may_store: bool) -> None:
    # Источники доставки могут давать разный объём метаданных. Первая запись неизменяема.
    conflict = revision.deleted != event.deleted or any(
        left is not None and right is not None and left != right
        for left, right in (
            (revision.published_at, event.published_at),
            (revision.telegram_protected_content, event.telegram_protected_content),
        )
    )
    if may_store and any(
        left is not None and right is not None and left != right
        for left, right in ((revision.title, event.title), (revision.text, event.text))
    ):
        conflict = True
    if conflict:
        raise SourceConflict("Эта ревизия уже записана с другим содержимым")


async def _existing_revisions(
    session: AsyncSession, source_id: UUID, records: tuple[SourceImportEvent, ...]
) -> dict[tuple[str, str], SourceRevision]:
    if not records:
        return {}
    matches = await session.scalars(
        select(SourceRevision).where(
            SourceRevision.source_id == source_id,
            tuple_(SourceRevision.external_id, SourceRevision.revision).in_(
                list({(event.external_id, event.revision) for event in records})
            ),
        )
    )
    return {(revision.external_id, revision.revision): revision for revision in matches}


async def _analysis_reobservations(
    session: AsyncSession,
    source: Source,
    records: tuple[SourceImportEvent, ...],
    existing: dict[tuple[str, str], SourceRevision],
) -> tuple[SourceImportEvent, ...]:
    if not _TEXT_ANALYSIS.issubset(source.permissions):
        return records
    versions = {
        revision.source_version
        for revision in existing.values()
        if revision.source_version != source.policy_version
    }
    if not versions:
        return records
    policies = dict(
        (
            await session.execute(
                select(SourceHistory.version, SourceHistory.settings).where(
                    SourceHistory.source_id == source.id,
                    SourceHistory.version.in_(versions),
                )
            )
        )
        .tuples()
        .all()
    )
    reread = {}
    for event in records:
        previous = existing.get((event.external_id, event.revision))
        if (
            previous is not None
            and previous.source_version in versions
            and event.text
            and not event.deleted
        ):
            policy = policies.get(previous.source_version)
            if not all(_snapshot_allows(policy, operation) for operation in _TEXT_ANALYSIS):
                reread[(event.external_id, event.revision)] = previous
    if not reread:
        return records
    used_revisions = set(
        await session.scalars(
            select(Draft.source_revision_id).where(
                Draft.source_revision_id.in_([item.id for item in reread.values()])
            )
        )
    )
    removed = set(
        await session.scalars(
            select(SourceRevision.id).where(
                SourceRevision.id.in_([item.id for item in reread.values()]), removed_revision()
            )
        )
    )
    observations = []
    for event in records:
        previous = reread.get((event.external_id, event.revision))
        if (
            previous is not None
            and previous.id not in used_revisions
            and previous.id not in removed
        ):
            _check_replay(previous, event, may_store=True)
            observed_revision = revision_digest(f"{source.kind}-analysis", event.revision)
            event = event.model_copy(update={"revision": observed_revision})
        observations.append(event)
    return tuple(observations)


async def _store_revision(
    session: AsyncSession,
    source: Source,
    event: SourceImportEvent,
    *,
    now: datetime,
    may_store: bool,
) -> SourceRevision:
    revision_id = uuid4()
    job = await enqueue(
        session,
        kind=SOURCE_REVISION_KIND,
        idempotency_key=str(revision_id),
        payload={"revision_id": str(revision_id)},
        now=now,
    )
    source.observation_number += 1
    revision = SourceRevision(
        id=revision_id,
        source_id=source.id,
        source_version=source.policy_version,
        source_name=source.display_name,
        source_external_id=source.external_id,
        external_id=event.external_id,
        revision=event.revision,
        url=event.url,
        published_at=as_utc(event.published_at) if event.published_at is not None else None,
        received_at=now,
        observation_number=source.observation_number,
        deleted=event.deleted,
        telegram_protected_content=event.telegram_protected_content,
        title=event.title if may_store and not event.deleted else None,
        text=event.text if may_store and not event.deleted else None,
        job_id=job.id,
    )
    session.add(revision)
    return revision


def _return_revision(revision: str, observation_number: int) -> str:
    return revision_digest("development-return", revision, str(observation_number))


async def import_source_batch(
    session: AsyncSession,
    batch: SourceImportBatch,
    *,
    now: datetime | None = None,
    snapshot_checkpoint: tuple[str | None, str | None] | None = None,
) -> SourceImportResult:
    """Импорт и контрольная точка входят в транзакцию вызывающей команды."""
    async with session.begin_nested():
        now = _now(now)
        source = await get_source(session, batch.source_id, lock=True)
        _check_version(source, batch.expected_version)
        await _require_available(session, source, now)
        existing = await _existing_revisions(session, source.id, batch.records)
        records = await _analysis_reobservations(session, source, batch.records, existing)
        if records != batch.records:
            existing.update(await _existing_revisions(session, source.id, records))
        stale_checkpoint = batch.advance_cursor and source.cursor != batch.expected_cursor
        if stale_checkpoint and (
            source.cursor != batch.next_cursor
            or (batch.initial_complete and source.initial_completed_at is None)
            or any((event.external_id, event.revision) not in existing for event in records)
        ):
            raise SourceConflict("Курсор источника изменился")
        latest: dict[str, SourceRevision] = {}
        if batch.advance_cursor:
            snapshot_checkpoint = (batch.expected_cursor, batch.next_cursor)
        if (
            source.kind == SourceKind.DEVELOPMENT
            and snapshot_checkpoint is not None
            and snapshot_checkpoint[0] == source.cursor
            and snapshot_checkpoint[1] != source.cursor
            and existing
            and not stale_checkpoint
        ):
            rows = await session.scalars(
                select(SourceRevision)
                .where(
                    SourceRevision.source_id == source.id,
                    SourceRevision.external_id.in_({item.external_id for item in records}),
                )
                .distinct(SourceRevision.external_id)
                .order_by(SourceRevision.external_id, SourceRevision.observation_number.desc())
            )
            latest = {row.external_id: row for row in rows}
        may_store = SourceOperation.STORE.value in source.permissions
        results: list[ImportedSourceRevision] = []
        for event in records:
            key = (event.external_id, event.revision)
            revision = existing.get(key)
            current = latest.get(event.external_id)
            if revision is not None and current is not None and revision.id != current.id:
                # Новый снимок может вернуть прежний текст. Сохраняем историю и ссылку на коммит.
                _check_replay(revision, event, may_store)
                if current.revision == _return_revision(event.revision, current.observation_number):
                    revision = current
                else:
                    event = event.model_copy(
                        update={
                            "revision": _return_revision(
                                event.revision, source.observation_number + 1
                            )
                        }
                    )
                    revision = None
            created = revision is None
            if revision is None:
                revision = await _store_revision(
                    session, source, event, now=now, may_store=may_store
                )
                existing[key] = revision
            else:
                _check_replay(revision, event, may_store)
            results.append(
                ImportedSourceRevision(
                    revision_id=revision.id, job_id=revision.job_id, created=created
                )
            )
        if not stale_checkpoint:
            if source.last_read_at is None or now > source.last_read_at:
                source.last_read_at = now
            if batch.advance_cursor:
                source.cursor = batch.next_cursor
                if batch.initial_complete and source.initial_completed_at is None:
                    source.initial_completed_at = now
        return SourceImportResult(
            source_id=source.id,
            cursor=source.cursor,
            initial_completed_at=source.initial_completed_at,
            records=results,
        )


async def prepare_source_revision(session: AsyncSession, lease: Lease) -> None:
    """Зафиксировать готовность ревизии в транзакции обработки задачи."""
    payload_id = lease.payload.get("revision_id")
    if not isinstance(payload_id, str) or set(lease.payload) != {"revision_id"}:
        raise InvalidJobPayload("Задача требует идентификатор ревизии источника")
    try:
        revision_id = UUID(payload_id)
    except ValueError:
        raise InvalidJobPayload("Недопустимый идентификатор ревизии источника") from None
    revision = await session.scalar(
        select(SourceRevision)
        .where(SourceRevision.id == revision_id, SourceRevision.job_id == lease.job_id)
        .with_for_update()
    )
    if revision is None:
        raise InvalidJobPayload("Ревизия источника не связана с задачей")
    if revision.prepared_at is None:
        revision.prepared_at = utc_now()


def revision_view(revision: SourceRevision, *, view_content: bool = False) -> SourceRevisionView:
    return SourceRevisionView(
        id=revision.id,
        source_id=revision.source_id,
        source_version=revision.source_version,
        source_name=revision.source_name,
        source_external_id=revision.source_external_id,
        external_id=revision.external_id,
        revision=revision.revision,
        url=revision.url,
        published_at=revision.published_at,
        received_at=revision.received_at,
        prepared_at=revision.prepared_at,
        deleted=revision.deleted,
        title=revision.title if view_content else None,
        text=revision.text if view_content else None,
    )


async def read_source_revisions(
    session: AsyncSession, source_id: UUID, *, limit: int, offset: int = 0
) -> list[SourceRevisionView]:
    source = await get_source(session, source_id, lock=True)
    try:
        await require_source_permission(session, source_id, SourceOperation.VIEW)
    except SourcePermissionDenied:
        can_view = False
    else:
        can_view = True

    if not can_view:
        rows = await session.scalars(
            select(SourceRevision)
            .where(SourceRevision.source_id == source.id, ~removed_revision())
            .options(defer(SourceRevision.title), defer(SourceRevision.text))
            .order_by(SourceRevision.observation_number.desc())
            .offset(offset)
            .limit(limit)
        )
        return [revision_view(row) for row in rows]

    records = await session.execute(
        select(SourceRevision, SourceHistory.settings, _newer_revision_exists().label("superseded"))
        .join(
            SourceHistory,
            (SourceRevision.source_id == SourceHistory.source_id)
            & (SourceRevision.source_version == SourceHistory.version),
        )
        .where(SourceRevision.source_id == source.id, ~removed_revision())
        .order_by(SourceRevision.observation_number.desc())
        .offset(offset)
        .limit(limit)
    )
    return [
        revision_view(
            row,
            view_content=(
                not row.deleted
                and not superseded
                and policy.get("url") == source.url
                and _snapshot_allows(policy, SourceOperation.VIEW)
            ),
        )
        for row, policy, superseded in records
    ]


async def active_development_sources(
    session: AsyncSession, *, write_lock: bool = False
) -> list[Source]:
    return list(
        await session.scalars(
            select(Source)
            .where(
                Source.kind == SourceKind.DEVELOPMENT,
                Source.status == SourceStatus.ACTIVE,
                Source.access == SourceAccess.PUBLIC,
            )
            .order_by(Source.id)
            .with_for_update(read=not write_lock)
        )
    )


def current_development_revisions(sources: list[Source]) -> Select[tuple[SourceRevision]]:
    return (
        select(SourceRevision)
        .join(Source, Source.id == SourceRevision.source_id)
        .join(
            SourceHistory,
            (SourceRevision.source_id == SourceHistory.source_id)
            & (SourceRevision.source_version == SourceHistory.version),
        )
        .where(
            SourceRevision.source_id.in_([source.id for source in sources]),
            Source.initial_completed_at.is_not(None),
            SourceHistory.settings["url"].as_string() == Source.url,
            SourceRevision.deleted.is_(False),
            ~removed_revision(),
            ~_newer_revision_exists(),
        )
        .order_by(
            SourceRevision.published_at,
            SourceRevision.source_external_id,
            SourceRevision.external_id,
            SourceRevision.id,
        )
    )


def development_history_ready(sources: list[Source]) -> bool:
    return any(source.initial_completed_at is not None for source in sources)
