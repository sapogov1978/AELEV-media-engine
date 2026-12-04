from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Literal, cast

import aelev_media_engine.adapters as package
from aelev_media_engine.adapter_discovery import discover_components

type AdapterComponent = Literal["cli", "integration"]
_INSTALLED_PATH = tuple(package.__path__)


def adapter_modules(component: AdapterComponent) -> Iterator[ModuleType]:
    return discover_components(package, _INSTALLED_PATH, "AELEV_MEDIA_ADAPTERS_DIR", component)


def normalize_destination(url: str) -> str:
    for module in adapter_modules("integration"):
        normalize = getattr(module, "normalize_destination", None)
        if callable(normalize):
            normalized = cast(Callable[[str], str | None], normalize)(url)
            if normalized is not None:
                return normalized
    return url
