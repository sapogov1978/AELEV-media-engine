import json
from collections.abc import Collection, Sequence
from uuid import UUID, uuid4

from pydantic import SecretStr, TypeAdapter
from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from aelev_media_engine.adapters.publication import PublicationAccountSetup, account_setups
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import (
    CredentialMode,
    Destination,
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

_SHARED_ACCESS = TypeAdapter(dict[str, str])


class PublicationConflict(ValueError):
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
            fields=[AdapterFieldView.model_validate(field) for field in setup.fields],
            analytics=setup.analytics,
        )
        for key, setup in sorted(_account_setups().items())
    ]


async def _latest_bindings(
    session: AsyncSession, destination_ids: Collection[UUID]
) -> dict[UUID, tuple[PublicationAccountBinding, bool]]:
    if not destination_ids:
        return {}
    usable = and_(
        Credential.revoked_at.is_(None),
        or_(Credential.expires_at.is_(None), Credential.expires_at > utc_now()),
    )
    rows = await session.execute(
        select(PublicationAccountBinding, usable)
        .join(Credential, PublicationAccountBinding.credential_id == Credential.id)
        .where(PublicationAccountBinding.destination_id.in_(destination_ids))
        .distinct(PublicationAccountBinding.destination_id)
        .order_by(
            PublicationAccountBinding.destination_id, PublicationAccountBinding.version.desc()
        )
    )
    return {binding.destination_id: (binding, available) for binding, available in rows.tuples()}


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
    bindings = await _latest_bindings(
        session,
        [
            item.id
            for platform in platforms
            if platform.adapter_key
            for item in platform.destinations
        ],
    )
    routes = {}
    if bindings:
        records = await session.scalars(
            select(ControlRoute)
            .where(ControlRoute.destination_id.in_(list(bindings)))
            .distinct(ControlRoute.destination_id)
            .order_by(ControlRoute.destination_id, ControlRoute.version.desc())
        )
        routes = {route.destination_id: route for route in records}
    views = []
    for platform in platforms:
        destinations = []
        for item in platform.destinations:
            binding = _current_binding(bindings.get(item.id), platform, item)
            route = routes.get(item.id)
            route_id = None
            if (
                binding is not None
                and route is not None
                and platform.enabled
                and item.enabled
                and route.platform_version == platform.version
                and route.destination_url == binding.destination_url
                and route.language == item.language
                and route.adapter_key == binding.adapter_key
                and route.credential_ref == str(binding.credential_id)
            ):
                route_id = route.id
            destinations.append(
                DestinationView(
                    id=item.id,
                    language=item.language,
                    url=item.url,
                    enabled=item.enabled,
                    credentials_configured=binding is not None,
                    control_route_id=route_id,
                )
            )
        views.append(
            PlatformView(
                id=platform.id,
                name=platform.name,
                enabled=platform.enabled,
                version=platform.version,
                adapter=platform.adapter_key,
                credential_mode=platform.credential_mode,
                destinations=destinations,
            )
        )
    return views


async def list_platforms(session: AsyncSession, principal: Principal) -> list[Platform]:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    return list(await session.scalars(select(Platform).order_by(Platform.name, Platform.id)))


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
            version=platform.version,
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


async def selected_platforms(
    session: AsyncSession, platform_ids: Collection[UUID]
) -> list[Platform]:
    if not platform_ids:
        return []
    return await _locked_platforms(session, Platform.id.in_(platform_ids))


async def platforms_by_name(session: AsyncSession, names: Collection[str]) -> list[Platform]:
    if not names:
        return []
    return await _locked_platforms(session, Platform.name.in_(names))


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


def _validate_account_fields(setup: PublicationAccountSetup, fields: AccountCredentials) -> None:
    allowed = {field.name for field in setup.fields}
    analytics_configured = any(
        field.purpose == "analytics" and field.name in fields for field in setup.fields
    )
    required = {
        field.name
        for field in setup.fields
        if field.required and (field.purpose == "publication" or analytics_configured)
    }
    if (
        set(fields) - allowed
        or required - set(fields)
        or any(not fields[name].get_secret_value() for name in required)
    ):
        raise InvalidPlatformAccount("Проверьте поля доступа по схеме адаптера")


def _shared_scope(adapter_key: str, platform_id: UUID) -> CredentialScope:
    return CredentialScope.for_hashed_account(adapter_key, str(platform_id), "shared_account_setup")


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
        secret = SecretStr(
            json.dumps({key: value.get_secret_value() for key, value in provided.items()})
        )
        platform.shared_credential_id = await vault.store(
            session, scope, secret, actor_id=principal.actor_id
        )
        fields = provided
    else:
        assert platform.shared_credential_id is not None
        secret = await vault.resolve(session, platform.shared_credential_id, scope)
        decoded = _SHARED_ACCESS.validate_json(secret.get_secret_value(), strict=True)
        fields = {key: SecretStr(value) for key, value in decoded.items()}
        _validate_account_fields(setup, fields)
    return {item.language: fields for item in destinations}


async def _configure_platform_accounts(
    session: AsyncSession,
    principal: Principal,
    platform: Platform,
    data: PlatformInput,
    *,
    refresh_routes: bool,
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
            vault = CredentialVault.from_environment()
            if data.credentials is not None or shared_targets:
                updates = await _apply_shared_credentials(
                    session, principal, platform, setup, vault, data.credentials, shared_targets
                )
            else:
                for requested_fields in updates.values():
                    _validate_account_fields(setup, requested_fields)
            for destination in platform.destinations:
                fields = updates.get(destination.language)
                if fields is None:
                    continue
                assert destination.url is not None
                prepared = await setup.prepare(
                    session, vault, principal.actor_id, destination.url, fields
                )
                previous = bindings.get(destination.id)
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
                    options=prepared.options,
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
    for destination in platform.destinations:
        if not destination.enabled or (not refresh_routes and destination.language not in updates):
            continue
        binding = _current_binding(bindings.get(destination.id), platform, destination)
        if binding is not None:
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


async def update_platform(
    session: AsyncSession, principal: Principal, platform_id: UUID, data: PlatformUpdate
) -> Platform:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    platform = await session.scalar(
        select(Platform)
        .where(Platform.id == platform_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if platform is None:
        raise PlatformNotFound("Площадка не найдена")
    if platform.version != data.expected_version:
        raise PublicationConflict("Площадка изменилась. Перечитайте её настройки.")

    requested = {item.language: item for item in data.destinations}
    adapter_key = _resolve_platform_adapter(data, platform.adapter_key)
    credential_mode = _credential_mode(data, platform.credential_mode)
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
        platform.credential_generation += 1
    changed = (
        reset_access
        or (platform.name, platform.enabled) != (data.name, data.enabled)
        or any(
            (current.url, current.enabled)
            != (requested[current.language].url, requested[current.language].enabled)
            for current in platform.destinations
        )
    )
    if changed:
        platform.name = data.name
        platform.enabled = data.enabled
        platform.adapter_key = adapter_key
        platform.credential_mode = credential_mode
        platform.version += 1
        for current in platform.destinations:
            desired = requested[current.language]
            current.url, current.enabled = desired.url, desired.enabled
        await _save_platform(session, principal, platform, "publication.platform_updated")
    await _configure_platform_accounts(session, principal, platform, data, refresh_routes=changed)
    if retired_shared is not None:
        try:
            await CredentialVault.from_environment().revoke(
                session, *retired_shared, actor_id=principal.actor_id
            )
        except (CredentialConfigurationError, CredentialUnavailable):
            raise PlatformAccountUnavailable("Не удалось заменить общий доступ") from None
    return platform
