from collections.abc import Iterator
from types import ModuleType
from typing import Literal

import aelev_media_engine.inbound_adapters as package
from aelev_media_engine.adapter_discovery import discover_components

_INSTALLED_PATH = tuple(package.__path__)


def inbound_adapter_modules(
    component: Literal["inbound", "cli"] = "inbound",
) -> Iterator[ModuleType]:
    return discover_components(
        package, _INSTALLED_PATH, "AELEV_MEDIA_INBOUND_ADAPTERS_DIR", component
    )
