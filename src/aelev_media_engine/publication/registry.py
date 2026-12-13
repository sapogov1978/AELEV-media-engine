import json
from collections.abc import Collection, Sequence
from uuid import UUID, uuid4

from pydantic import SecretStr, TypeAdapter
from sqlalchemy import ColumnElement, String, and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from aelev_media_engine.adapters.publication import (
    PreparedAccount,
    PublicationAccountSetup,
    account_setups,
)
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.control_route_models import (
    ControlApproval,
    ControlAttempt,
    ControlRoute,
)
from aelev_media_engine.publication.models import (
    CredentialMode,
    Destination,
    ManualDeliveryAttempt,
    Platform,
    PublicationAccountBinding,
)
from aelev_media_engine.publication.schemas import (
    AccountCredentials,
    AdapterFieldView,
    AdapterRequestDestination,
    AdapterRequestView,
    DestinationView,
    PlatformAdapterView,
    PlatformInput,
    PlatformUpdate,
    PlatformView,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential

_ACCOUNT_SETTINGS = TypeAdapter(dict[str, str])


class PublicationConflict(ValueError):
    pass


class ApprovalReplaced(PublicationConflict):
    """Задача относится к прежнему согласованию."""


class ChannelExcluded(PublicationConflict):
    pass


class PublicationDeferred(PublicationConflict):
    pass


class PlatformNotFound(LookupError):
    pass


class InvalidPlatformAccount(ValueError):
    pass


class PlatformAccountUnavailable(RuntimeError):
    pass


def _account_setups() -> dict[str, PublicationAccountSetup]:
    try:
        return account_setups()
    except (ImportError, OSError, ValueError):
        raise PlatformAccountUnavailable("Схема доступа адаптера недоступна") from None


def publication_adapter_keys() -> set[str]:
    return set(_account_setups())


def _compatible_adapters(
    setups: dict[str, PublicationAccountSetup], urls: Collection[str]
) -> list[str]:
    if not urls:
        return []
    return [
        key
        for key, setup in setups.items()
        if (matches := setup.matches_destination) is not None and all(map(matches, urls))
    ]


def _unique_adapter(matches: list[str]) -> str | None:
    return matches[0] if len(matches) == 1 else None


def _resolve_platform_adapter(data: PlatformInput, current: str | None = None) -> str | None:
    chosen = data.adapter if "adapter" in data.model_fields_set else current
    if chosen is not None:
        return chosen
    urls = [item.url for item in data.destinations if item.url is not None]
    return _unique_adapter(_compatible_adapters(_account_setups(), urls)) if urls else None


async def attach_available_adapters(session: AsyncSession) -> None:
    setups = account_setups()
    if not any(setup.matches_destination is not None for setup in setups.values()):
        return
    platforms = await session.scalars(
        select(Platform)
        .where(Platform.enabled, Platform.adapter_key.is_(None))
        .order_by(Platform.id)
        .with_for_update(skip_locked=True)
    )
    for platform in platforms:
        urls = [item.url for item in platform.destinations if item.url is not None]
        if adapter := _unique_adapter(_compatible_adapters(setups, urls)):
            # A detected adapter does not change existing destinations or control routes.
            platform.adapter_key = adapter
            record_audit(
                session,
                actor_id=None,
                subject_id=platform.id,
                action="publication.adapter_detected",
                now=utc_now(),
            )


def list_platform_adapters(principal: Principal) -> list[PlatformAdapterView]:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    return [
        PlatformAdapterView(
            key=key,
            display_name=setup.display_name or key,
            destination_field=setup.destination_field,
            fields=[AdapterFieldView.model_validate(field) for field in setup.fields]
            if setup.device_link is None
            else [],
            analytics=setup.analytics,
            browser_authorization=(
                setup.browser_authorization.for_instance() if setup.browser_authorization else None
            ),
            device_link=setup.device_link,
            text_limits=setup.text_limits,
        )
        for key, setup in sorted(_account_setups().items())
    ]


async def _latest_bindings(
    session: AsyncSession, destination_ids: Collection[UUID]
) -> dict[UUID, tuple[PublicationAccountBinding, bool]]:
    if not destination_ids:
        return {}
    rows = await session.execute(
        select(PublicationAccountBinding, _credential_available())
        .join(Credential, PublicationAccountBinding.credential_id == Credential.id)
        .where(PublicationAccountBinding.destination_id.in_(destination_ids))
        .distinct(PublicationAccountBinding.destination_id)
        .order_by(
            PublicationAccountBinding.destination_id, PublicationAccountBinding.version.desc()
        )
    )
    return {binding.destination_id: (binding, available) for binding, available in rows.tuples()}


def _credential_available() -> ColumnElement[bool]:
    return and_(
        Credential.revoked_at.is_(None),
        or_(Credential.expires_at.is_(None), Credential.expires_at > utc_now()),
    )


async def _active_credential_scopes(
    session: AsyncSession, references: Collection[UUID]
) -> dict[UUID, CredentialScope]:
    if not references:
        return {}
    result = await session.execute(
        select(Credential.id, Credential.provider, Credential.account, Credential.operation).where(
            Credential.id.in_(references), _credential_available()
        )
    )
    return {
        identifier: CredentialScope(provider, account, operation)
        for identifier, provider, account, operation in result
    }


async def _latest_control_routes(
    session: AsyncSession, destination_ids: Collection[UUID]
) -> dict[UUID, ControlRoute]:
    if not destination_ids:
        return {}
    records = await session.scalars(
        select(ControlRoute)
        .where(ControlRoute.destination_id.in_(destination_ids))
        .distinct(ControlRoute.destination_id)
        .order_by(ControlRoute.destination_id, ControlRoute.version.desc())
    )
    return {route.destination_id: route for route in records}


def _legacy_credential_id(
    platform: Platform, destination: Destination, route: ControlRoute | None
) -> UUID | None:
    if (
        route is None
        or route.platform_version != platform.version
        or route.destination_url != destination.url
        or route.language != destination.language
        or route.adapter_key != platform.adapter_key
    ):
        return None
    try:
        return UUID(route.credential_ref)
    except ValueError:
        return None


def _current_binding(
    candidate: tuple[PublicationAccountBinding, bool] | None,
    platform: Platform,
    destination: Destination,
) -> PublicationAccountBinding | None:
    if candidate is None:
        return None
    binding, available = candidate
    if available and _binding_matches(binding, platform, destination):
        return binding
    return None


def _binding_matches(
    binding: PublicationAccountBinding, platform: Platform, destination: Destination
) -> bool:
    return (
        binding.adapter_key == platform.adapter_key
        and binding.destination_url == destination.url
        and binding.credential_generation == platform.credential_generation
    )


async def platform_views(
    session: AsyncSession, platforms: Sequence[Platform]
) -> list[PlatformView]:
    ids = [
        item.id for platform in platforms if platform.adapter_key for item in platform.destinations
    ]
    bindings = await _latest_bindings(session, ids)
    routes = await _latest_control_routes(session, ids)
    legacy = {
        item.id: identifier
        for platform in platforms
        if platform.credential_mode == "separate"
        for item in platform.destinations
        if item.id not in bindings
        if (identifier := _legacy_credential_id(platform, item, routes.get(item.id))) is not None
    }
    active = await _active_credential_scopes(
        session,
        set(legacy.values())
        | {
            platform.shared_credential_id for platform in platforms if platform.shared_credential_id
        },
    )
    views = []
    for platform in platforms:
        shared_configured = (
            platform.adapter_key is not None
            and platform.shared_credential_id is not None
            and active.get(platform.shared_credential_id)
            == _shared_scope(platform.adapter_key, platform.id)
        )
        destinations = []
        for item in platform.destinations:
            binding = _current_binding(bindings.get(item.id), platform, item)
            route = routes.get(item.id)
            legacy_id = legacy.get(item.id)
            scope = active.get(legacy_id) if legacy_id is not None else None
            has_legacy = (
                scope is not None
                and scope.provider == platform.adapter_key
                and scope.operation == "publish"
            )
            credential_id = binding.credential_id if binding else legacy_id if has_legacy else None
            route_id = None
            if (
                credential_id is not None
                and route is not None
                and platform.enabled
                and item.enabled
                and route.platform_version == platform.version
                and route.destination_url == item.url
                and route.language == item.language
                and route.adapter_key == platform.adapter_key
                and route.credential_ref == str(credential_id)
            ):
                route_id = route.id
            destinations.append(
                DestinationView(
                    id=item.id,
                    language=item.language,
                    url=item.url,
                    enabled=item.enabled,
                    credentials_configured=credential_id is not None,
                    credential_fields=binding.credential_fields if binding else None,
                    control_route_id=route_id,
                    qualified_at=route.qualified_at if route_id and route else None,
                )
            )
        views.append(
            PlatformView(
                id=platform.id,
                name=platform.name,
                enabled=platform.enabled,
                version=platform.edit_version,
                adapter=platform.adapter_key,
                credential_mode=platform.credential_mode,
                shared_credentials_configured=shared_configured,
                shared_credential_fields=platform.shared_credential_fields
                if shared_configured
                else None,
                destinations=destinations,
            )
        )
    return views


async def list_platforms(session: AsyncSession, principal: Principal) -> list[Platform]:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    return list(
        await session.scalars(
            select(Platform)
            .where(Platform.deleted_at.is_(None))
            .order_by(Platform.name, Platform.id)
        )
    )


async def list_adapter_requests(
    session: AsyncSession, principal: Principal
) -> list[AdapterRequestView]:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    setups = _account_setups()
    platforms = await session.scalars(
        select(Platform)
        .options(joinedload(Platform.destinations))
        .where(
            Platform.enabled,
            Platform.adapter_key.is_(None),
            Platform.destinations.any(and_(Destination.enabled, Destination.url.is_not(None))),
        )
        .order_by(Platform.name, Platform.id)
    )
    return [
        AdapterRequestView(
            platform_id=platform.id,
            name=platform.name,
            version=platform.edit_version,
            destinations=[
                AdapterRequestDestination(language=destination.language, url=destination.url)
                for destination in platform.destinations
                if destination.enabled and destination.url is not None
            ],
        )
        for platform in platforms.unique()
        if not _compatible_adapters(
            setups, [item.url for item in platform.destinations if item.url is not None]
        )
    ]


async def active_publication_platforms(session: AsyncSession) -> list[Platform]:
    return await _locked_platforms(session, Platform.enabled.is_(True))


async def selected_platforms(
    session: AsyncSession, platform_ids: Collection[UUID]
) -> list[Platform]:
    if not platform_ids:
        return []
    return await _locked_platforms(session, Platform.id.in_(platform_ids))


async def platforms_by_name(session: AsyncSession, names: Collection[str]) -> list[Platform]:
    if not names:
        return []
    return await _locked_platforms(
        session, and_(Platform.deleted_at.is_(None), Platform.name.in_(names))
    )


async def available_platform_names(
    session: AsyncSession, languages: tuple[Language, ...]
) -> list[str]:
    return list(
        await session.scalars(
            select(Platform.name)
            .where(
                Platform.enabled,
                Platform.destinations.any(
                    and_(
                        Destination.enabled,
                        Destination.url.is_not(None),
                        Destination.language.in_(languages),
                    )
                ),
            )
            .order_by(Platform.name)
        )
    )


async def _locked_platforms(session: AsyncSession, matches: ColumnElement[bool]) -> list[Platform]:
    return list(
        await session.scalars(
            select(Platform)
            .where(matches)
            .order_by(Platform.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    )


def has_active_destination(platform: Platform, languages: tuple[Language, ...]) -> bool:
    return platform.enabled and any(
        destination.enabled and destination.url is not None and destination.language in languages
        for destination in platform.destinations
    )


async def _save_platform(
    session: AsyncSession, principal: Principal, platform: Platform, action: str
) -> None:
    record_audit(
        session, actor_id=principal.actor_id, subject_id=platform.id, action=action, now=utc_now()
    )
    try:
        await session.flush()
    except IntegrityError:
        raise PublicationConflict("Площадка с этим названием уже существует") from None


def _credential_mode(data: PlatformInput, current: CredentialMode | None = None) -> CredentialMode:
    separate = any(item.credentials is not None for item in data.destinations)
    shared = data.credentials is not None
    if shared and separate:
        raise InvalidPlatformAccount("Укажите общий доступ или доступ по языкам")
    provided: CredentialMode | None = "shared" if shared else "separate" if separate else None
    selected = data.credential_mode or current or provided or "shared"
    if provided is not None and provided != selected:
        raise InvalidPlatformAccount("Заполните поля выбранного режима доступа")
    return selected


def _credential_updates(data: PlatformInput) -> dict[Language, AccountCredentials]:
    updates = {}
    for item in data.destinations:
        if item.credentials is not None:
            if item.url is None:
                raise InvalidPlatformAccount("Укажите адрес назначения для настройки доступа")
            updates[item.language] = item.credentials
    return updates


def _required_account_fields(
    setup: PublicationAccountSetup, fields: AccountCredentials
) -> set[str]:
    analytics_configured = any(
        field.purpose == "analytics" and field.name in fields for field in setup.fields
    )
    return {
        field.name
        for field in setup.fields
        if field.required and (field.purpose == "publication" or analytics_configured)
    }


def _validate_account_fields(
    setup: PublicationAccountSetup, fields: AccountCredentials, *, allow_missing: bool = False
) -> None:
    allowed = {field.name for field in setup.fields}
    required = _required_account_fields(setup, fields)
    if (
        set(fields) - allowed
        or (not allow_missing and required - set(fields))
        or any(not fields[name].get_secret_value() for name in required & fields.keys())
    ):
        raise InvalidPlatformAccount("Проверьте поля доступа по схеме адаптера")


def _shared_scope(adapter_key: str, platform_id: UUID) -> CredentialScope:
    return CredentialScope.for_hashed_account(adapter_key, str(platform_id), "shared_account_setup")


def _destination_setup_scope(adapter_key: str, destination: Destination) -> CredentialScope:
    return CredentialScope.for_hashed_account(
        adapter_key, f"{destination.id}:{destination.url}", "destination_account_setup"
    )


def _encode_fields(fields: AccountCredentials) -> SecretStr:
    return SecretStr(json.dumps({key: value.get_secret_value() for key, value in fields.items()}))


async def _read_fields(
    session: AsyncSession, vault: CredentialVault, reference: UUID, scope: CredentialScope
) -> AccountCredentials:
    secret = await vault.resolve(session, reference, scope)
    values = _ACCOUNT_SETTINGS.validate_json(secret.get_secret_value(), strict=True)
    return {key: SecretStr(value) for key, value in values.items()}


async def _retain_fields(
    session: AsyncSession,
    vault: CredentialVault,
    reference: UUID,
    scope: CredentialScope,
    patch: AccountCredentials,
) -> AccountCredentials:
    try:
        saved = await _read_fields(session, vault, reference, scope)
    except CredentialUnavailable:
        return patch
    return saved | patch


async def _apply_shared_credentials(
    session: AsyncSession,
    principal: Principal,
    platform: Platform,
    setup: PublicationAccountSetup,
    vault: CredentialVault,
    provided: AccountCredentials | None,
    destinations: Sequence[Destination],
) -> dict[Language, AccountCredentials]:
    scope = _shared_scope(setup.key, platform.id)
    if provided is not None:
        _validate_account_fields(setup, provided)
        platform.shared_credential_id = await vault.store(
            session, scope, _encode_fields(provided), actor_id=principal.actor_id
        )
        platform.shared_credential_fields = sorted(provided)
        fields = provided
    else:
        assert platform.shared_credential_id is not None
        fields = await _read_fields(session, vault, platform.shared_credential_id, scope)
        _validate_account_fields(setup, fields)
    return {item.language: fields for item in destinations}


async def _prepare_destination(
    session: AsyncSession,
    vault: CredentialVault,
    principal: Principal,
    setup: PublicationAccountSetup,
    platform: Platform,
    destination: Destination,
    previous: tuple[PublicationAccountBinding, bool] | None,
    fields: AccountCredentials,
) -> tuple[PreparedAccount, AccountCredentials, UUID | None]:
    assert destination.url is not None
    current = _current_binding(previous, platform, destination)
    previous_setup = current.setup_credential_id if current else None
    if platform.credential_mode == "separate" and previous_setup is not None:
        fields = await _retain_fields(
            session, vault, previous_setup, _destination_setup_scope(setup.key, destination), fields
        )

    if (
        platform.credential_mode == "separate"
        and setup.replace_legacy is not None
        and _required_account_fields(setup, fields) - fields.keys()
    ):
        reference = current.credential_id if current else None
        if previous is None:
            routes = await _latest_control_routes(session, (destination.id,))
            reference = _legacy_credential_id(platform, destination, routes.get(destination.id))
        if reference is not None:
            scopes = await _active_credential_scopes(session, (reference,))
            scope = scopes.get(reference)
            if scope is not None and scope.provider == setup.key and scope.operation == "publish":
                _validate_account_fields(setup, fields, allow_missing=True)
                prepared = await setup.replace_legacy(
                    session, vault, principal.actor_id, destination.url, fields, scope
                )
                fields = prepared.setup_fields | fields
                _validate_account_fields(setup, fields)
                return prepared, fields, previous_setup

    _validate_account_fields(setup, fields)
    prepared = await setup.prepare(session, vault, principal.actor_id, destination.url, fields)
    return prepared, fields, previous_setup


async def _configure_platform_accounts(
    session: AsyncSession,
    principal: Principal,
    platform: Platform,
    data: PlatformInput,
    *,
    refresh_routes: bool,
    unchanged_destinations: Collection[UUID] = (),
    device_linked: bool = False,
) -> None:
    from aelev_media_engine.publication.control_routes import propose_control_route

    updates = _credential_updates(data)
    supplied = bool(updates) or data.credentials is not None
    adapter_key = platform.adapter_key
    if adapter_key is None:
        if supplied:
            raise InvalidPlatformAccount("Выберите адаптер для настройки доступа")
        return
    if not supplied and not refresh_routes and "adapter" not in data.model_fields_set:
        return

    bindings = await _latest_bindings(session, [item.id for item in platform.destinations])
    shared_targets = []
    if data.credentials is not None or platform.shared_credential_id is not None:
        for item in platform.destinations:
            previous = bindings.get(item.id)
            if item.enabled and (
                data.credentials is not None
                or previous is None
                or not _binding_matches(previous[0], platform, item)
            ):
                shared_targets.append(item)
    setup = None
    if supplied or shared_targets or "adapter" in data.model_fields_set:
        setup = _account_setups().get(adapter_key)
        if setup is None:
            raise InvalidPlatformAccount("Выберите адаптер из списка")
    if supplied or shared_targets:
        try:
            assert setup is not None
            if setup.device_link is not None and supplied and not device_linked:
                raise InvalidPlatformAccount("Подключите устройство через настройки площадки")
            vault = CredentialVault.from_environment()
            if data.credentials is not None or shared_targets:
                updates = await _apply_shared_credentials(
                    session, principal, platform, setup, vault, data.credentials, shared_targets
                )
            for destination in platform.destinations:
                fields = updates.get(destination.language)
                if fields is None:
                    continue
                previous = bindings.get(destination.id)
                prepared, complete, previous_setup = await _prepare_destination(
                    session, vault, principal, setup, platform, destination, previous, fields
                )
                existing = await session.get(PublicationAccountBinding, prepared.credential_id)
                if existing is not None:
                    if (
                        _current_binding(previous, platform, destination) is existing
                        and existing.options == prepared.options
                    ):
                        continue
                    raise InvalidPlatformAccount("Учётные данные уже связаны с назначением")
                new_binding = PublicationAccountBinding(
                    credential_id=prepared.credential_id,
                    destination_id=destination.id,
                    adapter_key=adapter_key,
                    destination_url=destination.url,
                    version=1 if previous is None else previous[0].version + 1,
                    credential_generation=platform.credential_generation,
                    credential_fields=sorted(complete),
                    options=prepared.options,
                )
                if platform.credential_mode == "separate":
                    scope = _destination_setup_scope(adapter_key, destination)
                    new_binding.setup_credential_id = await vault.store(
                        session, scope, _encode_fields(complete), actor_id=principal.actor_id
                    )
                    if previous_setup is not None:
                        await vault.revoke(
                            session, previous_setup, scope, actor_id=principal.actor_id
                        )
                session.add(new_binding)
                bindings[destination.id] = new_binding, True
            await session.flush()
        except (CredentialConfigurationError, ExternalRequestError):
            raise PlatformAccountUnavailable("Не удалось проверить доступ к площадке") from None
        except InvalidPlatformAccount:
            raise
        except (CredentialUnavailable, ValueError):
            raise InvalidPlatformAccount("Проверьте данные доступа к назначению") from None

    if not platform.enabled:
        return
    previous_routes = await _latest_control_routes(session, unchanged_destinations)
    for destination in platform.destinations:
        if not destination.enabled or (not refresh_routes and destination.language not in updates):
            continue
        binding = _current_binding(bindings.get(destination.id), platform, destination)
        if binding is not None:
            route = previous_routes.get(destination.id)
            if (
                route is not None
                and route.platform_version == platform.version - 1
                and route.language == destination.language
                and route.destination_url == binding.destination_url
                and route.adapter_key == binding.adapter_key
                and route.credential_ref == str(binding.credential_id)
            ):
                # В контрольную сумму согласования входит версия при создании маршрута.
                if route.proposed_platform_version is None:
                    route.proposed_platform_version = route.platform_version
                route.platform_version = platform.version
                continue
            await propose_control_route(
                session,
                destination.id,
                adapter_key=binding.adapter_key,
                credential_ref=str(binding.credential_id),
                expected_destination_url=binding.destination_url,
                now=utc_now(),
            )


async def create_platform(
    session: AsyncSession, principal: Principal, data: PlatformInput
) -> Platform:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    configured = await read_language_settings(session, lock=True)
    if {item.language for item in data.destinations} != set(configured.languages):
        raise InvalidPlatformAccount("Укажите по одному назначению для каждого языка редакции")
    platform = Platform(
        id=uuid4(),
        name=data.name,
        enabled=data.enabled,
        version=1,
        adapter_key=_resolve_platform_adapter(data),
        credential_mode=_credential_mode(data),
        destinations=[
            Destination(id=uuid4(), language=item.language, url=item.url, enabled=item.enabled)
            for item in sorted(data.destinations, key=lambda item: item.language.value)
        ],
    )
    session.add(platform)
    await _save_platform(session, principal, platform, "publication.platform_created")
    await _configure_platform_accounts(session, principal, platform, data, refresh_routes=False)
    return platform


async def _platform_for_change(
    session: AsyncSession, principal: Principal, platform_id: UUID, expected_version: int
) -> Platform:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    await read_language_settings(session, lock=True)
    platform = await session.scalar(
        select(Platform)
        .where(Platform.id == platform_id, Platform.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if platform is None:
        raise PlatformNotFound("Площадка не найдена")
    if platform.edit_version != expected_version:
        raise PublicationConflict("Площадка изменилась. Перечитайте её настройки.")
    return platform


async def _require_finished_attempts(session: AsyncSession, destinations: list[UUID]) -> None:
    pending = ("reserved", "accepted", "unknown")
    automatic = select(AutomaticDeliveryAttempt.id).where(
        AutomaticDeliveryAttempt.destination_id.in_(destinations),
        AutomaticDeliveryAttempt.state.in_(pending),
    )
    control = (
        select(ControlAttempt.id)
        .join(ControlApproval, ControlApproval.id == ControlAttempt.approval_id)
        .join(ControlRoute, ControlRoute.id == ControlApproval.route_id)
        .where(ControlRoute.destination_id.in_(destinations), ControlAttempt.state.in_(pending))
    )
    manual = select(ManualDeliveryAttempt.id).where(
        ManualDeliveryAttempt.destination_id.in_(destinations),
        ManualDeliveryAttempt.state == "started",
    )
    if await session.scalar(select(or_(automatic.exists(), control.exists(), manual.exists()))):
        raise PublicationConflict(
            "Отправка ещё не завершена. Проверьте её результат и повторите удаление."
        )


async def _cancel_pending_deliveries(
    session: AsyncSession, principal: Principal, destinations: list[UUID]
) -> None:
    now = utc_now()
    # Блокировка площадки исключает новый резерв до конца транзакции.
    automatic = await session.scalars(
        update(AutomaticDeliveryIntent)
        .where(
            AutomaticDeliveryIntent.destination_id.in_(destinations),
            AutomaticDeliveryIntent.cancelled_at.is_(None),
            ~select(AutomaticDeliveryAttempt.id)
            .where(
                AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
                AutomaticDeliveryAttempt.state != "absent",
            )
            .exists(),
        )
        .values(cancelled_at=now)
        .returning(AutomaticDeliveryIntent.id)
    )
    controls = await session.scalars(
        update(ControlApproval)
        .where(
            ControlApproval.route_id.in_(
                select(ControlRoute.id).where(ControlRoute.destination_id.in_(destinations))
            ),
            ControlApproval.revoked_at.is_(None),
            ~select(ControlAttempt.id)
            .where(ControlAttempt.approval_id == ControlApproval.id)
            .exists(),
        )
        .values(revoked_at=now)
        .returning(ControlApproval.id)
    )
    for identifiers, action in (
        (automatic, "publication.automatic_cancelled"),
        (controls, "publication.control_revoked"),
    ):
        for identifier in identifiers:
            record_audit(
                session, actor_id=principal.actor_id, subject_id=identifier, action=action, now=now
            )


async def _revoke_platform_access(
    session: AsyncSession, principal: Principal, platform: Platform, destinations: list[UUID]
) -> None:
    references = {
        ref
        for row in await session.execute(
            select(
                PublicationAccountBinding.credential_id,
                PublicationAccountBinding.setup_credential_id,
            ).where(PublicationAccountBinding.destination_id.in_(destinations))
        )
        for ref in row
        if ref is not None
    }
    if platform.shared_credential_id is not None:
        references.add(platform.shared_credential_id)
    if not references:
        return
    # Старый маршрут другой площадки может использовать тот же доступ к публикации.
    other_routes = select(ControlRoute.credential_ref).where(
        ControlRoute.destination_id.not_in(destinations)
    )
    rows = await session.execute(
        select(Credential.id, Credential.provider, Credential.account, Credential.operation)
        .where(
            Credential.id.in_(references),
            Credential.revoked_at.is_(None),
            Credential.id.cast(String).not_in(other_routes),
        )
        .order_by(Credential.id)
    )
    try:
        vault = CredentialVault.from_environment()
        for reference, provider, account, operation in rows:
            await vault.revoke(
                session,
                reference,
                CredentialScope(provider, account, operation),
                actor_id=principal.actor_id,
            )
    except (CredentialConfigurationError, CredentialUnavailable):
        raise PlatformAccountUnavailable("Не удалось отозвать доступ к площадке") from None


async def delete_platform(
    session: AsyncSession, principal: Principal, platform_id: UUID, expected_version: int
) -> None:
    platform = await _platform_for_change(session, principal, platform_id, expected_version)
    destinations = [item.id for item in platform.destinations]
    await _require_finished_attempts(session, destinations)
    await _cancel_pending_deliveries(session, principal, destinations)
    await _revoke_platform_access(session, principal, platform, destinations)
    platform.deleted_at = utc_now()
    platform.enabled = False
    platform.version += 1
    platform.shared_credential_id = None
    platform.shared_credential_fields = None
    for item in platform.destinations:
        item.enabled = False
    await _save_platform(session, principal, platform, "publication.platform_deleted")


async def update_platform(
    session: AsyncSession,
    principal: Principal,
    platform_id: UUID,
    data: PlatformUpdate,
    *,
    device_linked: bool = False,
) -> Platform:
    platform = await _platform_for_change(session, principal, platform_id, data.expected_version)

    requested = {item.language: item for item in data.destinations}
    if requested.keys() != {item.language for item in platform.destinations}:
        raise PublicationConflict("Языки площадки изменились. Откройте её настройки повторно.")
    adapter_key = _resolve_platform_adapter(data, platform.adapter_key)
    credential_mode = _credential_mode(data, platform.credential_mode)
    if (
        data.credentials is not None
        and credential_mode == platform.credential_mode == "shared"
        and adapter_key is not None
        and adapter_key == platform.adapter_key
        and platform.shared_credential_id is not None
    ):
        try:
            fields = await _retain_fields(
                session,
                CredentialVault.from_environment(),
                platform.shared_credential_id,
                _shared_scope(adapter_key, platform.id),
                data.credentials,
            )
        except (CredentialConfigurationError, ValueError):
            raise PlatformAccountUnavailable("Не удалось прочитать общий доступ") from None
        data = data.model_copy(update={"credentials": fields})
    reset_access = (
        credential_mode != platform.credential_mode
        or adapter_key != platform.adapter_key
        or data.credentials is not None
    )
    retired_shared = None
    if reset_access:
        if platform.shared_credential_id is not None:
            assert platform.adapter_key is not None
            retired_shared = (
                platform.shared_credential_id,
                _shared_scope(platform.adapter_key, platform.id),
            )
        platform.shared_credential_id = None
        platform.shared_credential_fields = None
        platform.credential_generation += 1
    platform_changed = (platform.name, platform.enabled) != (data.name, data.enabled)
    changed_destinations = {
        current.id
        for current in platform.destinations
        if (current.url, current.enabled)
        != (requested[current.language].url, requested[current.language].enabled)
    }
    destinations_changed = platform_changed or bool(changed_destinations)
    changed = destinations_changed or reset_access
    unchanged_destinations = []
    if changed_destinations and not platform_changed and not reset_access:
        unchanged_destinations = [
            item.id
            for item in platform.destinations
            if item.enabled and item.id not in changed_destinations
        ]
    separate_edit = not changed and bool(_credential_updates(data))
    if changed:
        if not destinations_changed:
            platform.access_only_updates += 1
        platform.name = data.name
        platform.enabled = data.enabled
        platform.adapter_key = adapter_key
        platform.credential_mode = credential_mode
        platform.version += 1
        for current in platform.destinations:
            desired = requested[current.language]
            current.url, current.enabled = desired.url, desired.enabled
    elif separate_edit:
        platform.credential_edits += 1
    if changed or separate_edit:
        await _save_platform(session, principal, platform, "publication.platform_updated")
    await _configure_platform_accounts(
        session,
        principal,
        platform,
        data,
        refresh_routes=changed,
        unchanged_destinations=unchanged_destinations,
        device_linked=device_linked,
    )
    if retired_shared is not None:
        try:
            await CredentialVault.from_environment().revoke(
                session, *retired_shared, actor_id=principal.actor_id
            )
        except (CredentialConfigurationError, CredentialUnavailable):
            raise PlatformAccountUnavailable("Не удалось заменить общий доступ") from None
    return platform
