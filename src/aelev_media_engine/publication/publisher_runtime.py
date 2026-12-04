import logging
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.adapters.publication import PublicationIntegration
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
from aelev_media_engine.worker import JobHandler

type ControlValidator = Callable[[str | None, str], str]
type _LoadPublication = Callable[
    [async_sessionmaker[AsyncSession], ImageStorage | None], PublicationIntegration | None
]
logger = logging.getLogger(__name__)


def _configured_integrations(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None
) -> dict[str, PublicationIntegration]:
    integrations: dict[str, PublicationIntegration] = {}
    for module in adapter_modules("integration"):
        factory = getattr(module, "load_publication", None)
        if not callable(factory):
            continue
        integration = cast(_LoadPublication, factory)(sessions, image_storage)
        if integration is None:
            continue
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
    refresh: Callable[[], None]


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
    configured = dict(handlers)
    control_handler = build_control_delivery_handler(
        control, without_lookup=controls_without_lookup
    )
    automatic_handler = build_automatic_delivery_handler(automatic, admit=admit_automatic_delivery)

    def load() -> None:
        integrations = (
            _configured_integrations(sessions, image_storage)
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

    def refresh() -> None:
        try:
            load()
        except (ImportError, OSError, ValueError) as error:
            logger.warning("Настройки адаптеров не приняли обновление (%s)", type(error).__name__)

    load()
    return PublicationRuntime(
        configured,
        control.keys(),
        automatic.keys(),
        automatic,
        validators,
        controls_without_lookup,
        refresh,
    )
