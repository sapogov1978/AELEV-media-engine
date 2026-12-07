from __future__ import annotations

import re
from typing import ClassVar

from pydantic_core import core_schema
from sqlalchemy import String, TypeDecorator
from sqlalchemy.engine import Dialect

LANGUAGE_LENGTH = 63
_TAG = re.compile(
    r"([a-zA-Z]{2,8})(-[a-zA-Z]{4})?(-[a-zA-Z]{2}|-[0-9]{3})?"
    r"((?:-[a-zA-Z0-9]{5,8}|-[0-9][a-zA-Z0-9]{3})*)"
)


class Language(str):
    RU: ClassVar[Language]
    EN: ClassVar[Language]
    SR: ClassVar[Language]
    SR_LATN: ClassVar[Language]

    def __new__(cls, value: str) -> Language:
        tag = value.strip()
        match = _TAG.fullmatch(tag) if len(tag) <= LANGUAGE_LENGTH else None
        if match is None:
            raise ValueError("Укажите код языка, например fr или pt-BR")
        base, script, region, variants = match.groups()
        if base.lower() in {"und", "zxx"}:
            raise ValueError("Укажите язык текста")
        return super().__new__(
            cls, base.lower() + (script or "").title() + (region or "").upper() + variants.lower()
        )

    @property
    def value(self) -> str:
        return str(self)

    @property
    def base(self) -> str:
        return self.partition("-")[0]

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _source: object, _handler: object
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls, core_schema.str_schema(strict=True, max_length=LANGUAGE_LENGTH)
        )


Language.RU = Language("ru")
Language.EN = Language("en")
Language.SR = Language("sr")
Language.SR_LATN = Language("sr-Latn")
MaterialLanguage = Language
LEGACY_LANGUAGES = (Language.RU, Language.SR_LATN, Language.EN)


class LanguageColumn(TypeDecorator[Language]):
    impl = String(LANGUAGE_LENGTH)
    cache_ok = True

    def process_result_value(self, value: str | None, dialect: Dialect) -> Language | None:
        return Language(value) if value is not None else None
