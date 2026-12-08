"""Настройки, действующие для запроса и задач одной установки."""

import os
from collections import ChainMap
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

_environment: ContextVar[dict[str, str] | None] = ContextVar("runtime_environment", default=None)


def runtime_environment() -> Mapping[str, str]:
    overrides = _environment.get()
    return os.environ if overrides is None else ChainMap(overrides, os.environ)


@contextmanager
def runtime_overrides(values: Mapping[str, str]) -> Iterator[None]:
    token = _environment.set(dict(values))
    try:
        yield
    finally:
        _environment.reset(token)
