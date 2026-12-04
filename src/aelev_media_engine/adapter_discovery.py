import os
from collections.abc import Iterator
from importlib import import_module, invalidate_caches
from pathlib import Path
from pkgutil import iter_modules
from threading import RLock
from types import ModuleType

_LOCK = RLock()


def discover_components(
    namespace: ModuleType, installed: tuple[str, ...], setting: str, component: str
) -> Iterator[ModuleType]:
    """Загрузить модули из пакета и каталога оператора."""
    paths = list(installed)
    if directory := os.environ.get(setting, "").strip():
        extra = str(Path(directory).resolve())
        if extra not in paths:
            paths.append(extra)
    modules = []
    with _LOCK:
        namespace.__path__ = paths
        invalidate_caches()
        for entry in sorted(iter_modules(paths), key=lambda item: item.name):
            if not entry.ispkg:
                continue
            qualified = f"{namespace.__name__}.{entry.name}.{component}"
            try:
                modules.append(import_module(qualified))
            except ModuleNotFoundError as error:
                if error.name != qualified:
                    raise
    yield from modules
