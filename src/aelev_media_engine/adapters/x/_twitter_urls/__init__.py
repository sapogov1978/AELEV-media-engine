"""Использовать только правила ссылок из twitter-text-parser 3.0.0."""

from collections.abc import Callable
from importlib import import_module
from importlib.metadata import distribution
from typing import TypedDict


class _Link(TypedDict):
    url: str
    indices: list[int]


# Основной модуль twitter_text загружает таблицу эмодзи через устаревший pkg_resources.
# Для ссылок нужны только extract_urls и его относительные импорты. Эмодзи обрабатывает emoji.
__path__ = [str(distribution("twitter-text-parser").locate_file("twitter_text"))]
extract_urls_with_indices: Callable[[str], list[_Link]] = import_module(
    ".extract_urls", __name__
).extract_urls_with_indices
