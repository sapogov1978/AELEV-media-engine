import os
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

POSTGRES_DRIVERS = {"postgres", "postgresql", "postgresql+psycopg"}


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    database_url: SecretStr
    bootstrap_token: SecretStr | None = None
    readiness_timeout_seconds: float = Field(default=2, gt=0, le=30)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
        except ArgumentError:
            raise ValueError("требуется корректный URL PostgreSQL") from None
        if url.drivername not in POSTGRES_DRIVERS or not url.database:
            raise ValueError("требуется URL PostgreSQL с именем базы")
        return value

    @classmethod
    def from_environment(cls) -> Self:
        return cls.model_validate(
            {
                name: os.environ[key]
                for name, key in {
                    "database_url": "AELEV_MEDIA_DATABASE_URL",
                    "bootstrap_token": "AELEV_MEDIA_BOOTSTRAP_TOKEN",
                    "readiness_timeout_seconds": "AELEV_MEDIA_READINESS_TIMEOUT_SECONDS",
                }.items()
                if os.environ.get(key)
            }
        )

    def sqlalchemy_url(self) -> URL:
        return make_url(self.database_url.get_secret_value()).set(drivername="postgresql+psycopg")
