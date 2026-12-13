import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Set
from dataclasses import dataclass
from functools import partial
from typing import Protocol, cast

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.adapters.publication import (
    AudienceReader,
    AudienceReaders,
    PublicationAccountSetup,
    PublicationIntegration,
)
from aelev_media_engine.analytics.contracts import MetricsProvider
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND, build_metrics_handler
from aelev_media_engine.editorial.external_ranking import RANKING_KIND
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
)
from aelev_media_engine.publication.control_transport import ControlDeliveryAdapter
from aelev_media_engine.publication.control_worker import (
    CONTROL_DELIVERY_KIND,
    build_control_delivery_handler,
)
from aelev_media_engine.publication.models import Destination, Platform, PublicationAccountBinding
from aelev_media_engine.publication.registry import attach_available_adapters
from aelev_media_engine.worker import JobHandler

type ControlValidator = Callable[[str | None, str], str]
type _LoadPublication = Callable[
    [async_sessionmaker[AsyncSession], ImageStorage | None], PublicationIntegration | None
]
type _StoredAccount = dict[str, JsonValue]


class _LoadStoredPublication(Protocol):
    def __call__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None,
        *,
        stored_accounts: tuple[_StoredAccount, ...],
    ) -> PublicationIntegration | None: ...


logger = logging.getLogger(__name__)


def _configured_integrations(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    stored: Mapping[str, list[_StoredAccount]],
) -> dict[str, PublicationIntegration]:
    integrations: dict[str, PublicationIntegration] = {}
    for module in adapter_modules("integration"):
        factory = getattr(module, "load_publication", None)
        if not callable(factory):
            continue
        setup = getattr(module, "PUBLICATION_ACCOUNT_SETUP", None)
        if isinstance(setup, PublicationAccountSetup) and (accounts := stored.get(setup.key)):
            integration = cast(_LoadStoredPublication, factory)(
                sessions, image_storage, stored_accounts=tuple(accounts)
            )
        else:
            integration = cast(_LoadPublication, factory)(sessions, image_storage)
        if integration is None:
            continue
        if isinstance(setup, PublicationAccountSetup) and integration.key != setup.key:
            raise ValueError("Ключ интеграции отличается от ключа настройки доступа")
        if integration.key in integrations:
            raise ValueError("Ключ интеграции публикации указан несколько раз")
        integrations[integration.key] = integration
    return integrations


@dataclass(frozen=True, slots=True)
class PublicationRuntime:
    handlers: dict[str, JobHandler]
    control_adapter_keys: Set[str]
    automatic_adapter_keys: Set[str]
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter]
    control_validators: Mapping[str, ControlValidator]
    controls_without_lookup: Set[str]
    metrics_providers: Mapping[str, MetricsProvider]
    audience: AudienceReaders
    refresh: Callable[[], Awaitable[None]]


def configure_publication_runtime(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, JobHandler],
    *,
    control_adapters: Mapping[str, ControlDeliveryAdapter] | None = None,
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    image_storage: ImageStorage | None = None,
) -> PublicationRuntime:
    control: dict[str, ControlDeliveryAdapter] = {}
    automatic: dict[str, AutomaticDeliveryAdapter] = {}
    validators: dict[str, ControlValidator] = {}
    controls_without_lookup: set[str] = set()
    metrics: dict[str, MetricsProvider] = {}
    audience: dict[tuple[str, str], AudienceReader] = {}
    configured = dict(handlers)
    refresh_lock = asyncio.Lock()
    control_handler = build_control_delivery_handler(
        control, without_lookup=controls_without_lookup
    )
    automatic_handler = build_automatic_delivery_handler(
        automatic, admit=partial(admit_automatic_delivery, ranked_external=RANKING_KIND in handlers)
    )
    configured[METRICS_COLLECTION_KIND] = build_metrics_handler(metrics)

    def load(stored: Mapping[str, list[_StoredAccount]]) -> None:
        integrations = (
            _configured_integrations(sessions, image_storage, stored)
            if control_adapters is None or automatic_adapters is None
            else {}
        )
        next_control = (
            {key: item.control for key, item in integrations.items() if item.control is not None}
            if control_adapters is None
            else control_adapters
        )
        next_automatic = (
            {
                key: item.automatic
                for key, item in integrations.items()
                if item.automatic is not None
            }
            if automatic_adapters is None
            else automatic_adapters
        )
        control.clear()
        control.update(next_control)
        automatic.clear()
        automatic.update(next_automatic)
        metrics.clear()
        metrics.update(
            (key, integration.metrics)
            for key, integration in integrations.items()
            if integration.metrics is not None
        )
        audience.clear()
        audience.update(
            (target, reader)
            for integration in integrations.values()
            for target, reader in integration.audience.items()
        )
        validators.clear()
        controls_without_lookup.clear()
        if control_adapters is None:
            validators.update(
                (key, item.validate_control)
                for key, item in integrations.items()
                if item.validate_control is not None
            )
            controls_without_lookup.update(
                key for key, item in integrations.items() if not item.control_lookup
            )
        if control:
            configured[CONTROL_DELIVERY_KIND] = control_handler
        else:
            configured.pop(CONTROL_DELIVERY_KIND, None)
        if automatic:
            configured[AUTOMATIC_DELIVERY_KIND] = automatic_handler
        else:
            configured.pop(AUTOMATIC_DELIVERY_KIND, None)

    async def refresh() -> None:
        if control_adapters is not None and automatic_adapters is not None:
            return
        async with refresh_lock:
            try:
                stored: dict[str, list[_StoredAccount]] = defaultdict(list)
                async with sessions.begin() as session:
                    await attach_available_adapters(session)
                    rows = await session.scalars(
                        select(PublicationAccountBinding)
                        .join(Destination)
                        .join(Platform)
                        .where(Platform.deleted_at.is_(None))
                    )
                    for binding in rows:
                        stored[binding.adapter_key].append(
                            {**binding.options, "credential_id": str(binding.credential_id)}
                        )
                load(stored)
            except (ImportError, OSError, TypeError, ValueError, SQLAlchemyError) as error:
                logger.warning("Не удалось обновить настройки адаптеров (%s)", type(error).__name__)

    load({})
    return PublicationRuntime(
        configured,
        control.keys(),
        automatic.keys(),
        automatic,
        validators,
        controls_without_lookup,
        metrics,
        audience,
        refresh,
    )
