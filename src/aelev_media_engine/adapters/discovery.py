import os
from collections.abc import Callable, Iterator
from importlib import import_module, invalidate_caches
from pathlib import Path
from pkgutil import iter_modules
from threading import RLock
from types import ModuleType
from typing import Literal, cast

import aelev_media_engine.adapters as package

type AdapterComponent = Literal["cli", "inbound", "integration", "sources"]
_INSTALLED_PATH = tuple(package.__path__)
_LOCK = RLock()


def adapter_modules(component: AdapterComponent) -> Iterator[ModuleType]:
    """Загрузить компоненты адаптеров из поставки и каталога оператора."""
    paths = list(_INSTALLED_PATH)
    if directory := os.environ.get("AELEV_MEDIA_ADAPTERS_DIR", "").strip():
        extra = str(Path(directory).resolve())
        if extra not in paths:
            paths.append(extra)
    modules = []
    with _LOCK:
        package.__path__ = paths
        invalidate_caches()
        for entry in sorted(iter_modules(paths), key=lambda item: item.name):
            if not entry.ispkg:
                continue
            qualified = f"{package.__name__}.{entry.name}.{component}"
            try:
                modules.append(import_module(qualified))
            except ModuleNotFoundError as error:
                if error.name != qualified:
                    raise
    yield from modules


def normalize_destination(url: str) -> str:
    for module in adapter_modules("integration"):
        normalize = getattr(module, "normalize_destination", None)
        if callable(normalize):
            normalized = cast(Callable[[str], str | None], normalize)(url)
            if normalized is not None:
                return normalized
    return url
