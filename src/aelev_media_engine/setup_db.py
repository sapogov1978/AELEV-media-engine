"""Подключение базы и создание первой учётной записи."""

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

import httpcore
from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.config import POSTGRES_DRIVERS, Settings
from aelev_media_engine.db import Base, check_schema, create_engine, create_sessions
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.api import _create_actor, lock_actor_administration
from aelev_media_engine.security.models import Actor, Role
from aelev_media_engine.security.sessions import hash_password, verify_password
from aelev_media_engine.setup_config import DatabaseInput


class InstallationError(ValueError):
    pass


class InstallationBinding(Base):
    __tablename__ = "installation_bindings"

    id: Mapped[int] = mapped_column(primary_key=True)
    identity: Mapped[UUID]
    configuration: Mapped[bytes | None]
    version: Mapped[int] = mapped_column(server_default="0")


async def _neon_connection(data: DatabaseInput) -> str:
    assert data.neon is not None
    params = {"pooled": "false"}
    for name, value in (
        ("branch_id", data.neon.branch_id),
        ("database_name", data.database),
        ("role_name", data.username),
    ):
        if value:
            params[name] = value
    try:
        endpoint = f"https://console.neon.tech/api/v2/projects/{data.neon.project_id}"
        async with (
            asyncio.timeout(8),
            httpcore.AsyncConnectionPool(ssl_context=httpcore.default_ssl_context()) as client,
        ):
            response = await client.request(
                "GET",
                f"{endpoint}/connection_uri?{urlencode(params)}",
                headers=[("Authorization", f"Bearer {data.neon.api_key.get_secret_value()}")],
            )
            if response.status == 200:
                uri = json.loads(response.content)["uri"]
                if isinstance(uri, str):
                    return uri
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        TimeoutError,
        KeyError,
        TypeError,
        ValueError,
    ):
        pass
    raise InstallationError("Neon не выдал адрес базы. Проверьте параметры проекта и доступ.")


async def resolve_database(data: DatabaseInput) -> SecretStr:
    if data.neon is not None and data.kind != "neon":
        raise InstallationError("Выберите Neon для подключения через API.")
    if data.neon is not None:
        address = await _neon_connection(data)
    elif data.url is not None:
        address = data.url.get_secret_value()
    else:
        if not all((data.host, data.database, data.username, data.password)):
            raise InstallationError("Укажите адрес сервера, имя базы, логин и пароль.")
        assert data.password is not None
        address = URL.create(
            "postgresql",
            username=data.username,
            password=data.password.get_secret_value(),
            host=data.host,
            port=data.port,
            database=data.database,
            query={"sslmode": data.tls},
        ).render_as_string(hide_password=False)
    try:
        url = make_url(address)
        if (
            url.drivername not in POSTGRES_DRIVERS
            or not url.host
            or not url.database
            or not url.username
            or not url.password
            or "," in url.host
            or "/" in url.host
            or set(url.query) - {"sslmode", "channel_binding", "options"}
        ):
            raise ValueError
        options = url.query.get("options")
        if options is not None and (
            not isinstance(options, str)
            or re.fullmatch(r"-csearch_path=[A-Za-z_][A-Za-z0-9_]*(?:,pg_catalog)?", options)
            is None
        ):
            raise ValueError
        if data.kind == "neon":
            host, dot, domain = url.host.partition(".")
            if not dot or not domain.endswith(".neon.tech"):
                raise InstallationError("Укажите адрес PostgreSQL из Neon.")
            url = url.set(host=f"{host.removesuffix('-pooler')}.{domain}")
            if url.query.get("sslmode") not in ("require", "verify-ca", "verify-full"):
                url = url.update_query_dict({"sslmode": "require"})
        return SecretStr(url.render_as_string(hide_password=False))
    except InstallationError:
        raise
    except (SQLAlchemyError, ValueError):
        raise InstallationError("Некорректный адрес PostgreSQL.") from None


async def check_database(
    url: SecretStr, *, identity: UUID | None = None, create_schema_objects: bool = False
) -> None:
    engine = create_engine(Settings(database_url=url))
    try:
        async with asyncio.timeout(10), engine.connect() as connection:
            version = await connection.scalar(text("SHOW server_version_num"))
            if version is None or int(version) // 10_000 != 18:
                raise InstallationError("Нужна база PostgreSQL 18.")
            if create_schema_objects and not await connection.scalar(
                text("SELECT has_schema_privilege(current_schema(), 'CREATE')")
            ):
                raise InstallationError("Дайте роли PostgreSQL право создавать объекты в схеме.")
            if identity is not None:
                bound = await connection.scalar(
                    select(InstallationBinding.identity).where(InstallationBinding.id == 1)
                )
                if bound != identity:
                    raise InstallationError("Это другая установка. Укажите адрес прежней базы.")
                await check_schema(connection)
    except (SQLAlchemyError, TimeoutError):
        raise InstallationError(
            "Не удалось подключить базу. Проверьте адрес, пароль и права."
        ) from None
    finally:
        await engine.dispose()


def _migrate(url: SecretStr, directory: Path) -> None:
    config = Config(str(directory / "alembic.ini"))
    config.set_main_option("script_location", str(directory / "migrations"))
    config.attributes["installation_database_url"] = url
    command.upgrade(config, "head")


async def initialize_database(
    url: SecretStr, identity: UUID, login: str, password: SecretStr, *, directory: Path
) -> None:
    engine = create_engine(Settings(database_url=url))
    try:
        await check_database(url)
        async with engine.connect() as connection:
            locked = await connection.scalar(
                text(
                    "SELECT pg_try_advisory_lock("
                    "hashtextextended('installation:' || current_schema(), 0))"
                )
            )
            if not locked:
                raise InstallationError("Идёт настройка этой базы. Повторите запрос позже.")
            if await connection.scalar(text("SELECT to_regclass('actors') IS NOT NULL")):
                existing = await connection.scalar(select(Actor.id).limit(1))
                if existing is not None:
                    if await connection.scalar(
                        text("SELECT to_regclass('installation_bindings') IS NOT NULL")
                    ):
                        binding = await connection.scalar(select(InstallationBinding.identity))
                        actor = (
                            await connection.execute(
                                select(Actor.login, Actor.password_hash).where(
                                    Actor.enabled, Actor.login == login.lower()
                                )
                            )
                        ).one_or_none()
                        if (
                            binding == identity
                            and actor
                            and await verify_password(password, actor[1])
                        ):
                            return
                    raise InstallationError("В базе уже есть пользователи. Выберите пустую базу.")
            await connection.commit()
            await asyncio.to_thread(_migrate, url, directory)
            digest = await hash_password(password)
            async with create_sessions(engine).begin() as session:
                await lock_actor_administration(session)
                if await session.scalar(select(Actor.id).limit(1)) is not None:
                    raise InstallationError("Администратор уже создан.")
                await _create_actor(
                    session,
                    login=login.lower(),
                    hashed_password=digest,
                    roles=frozenset({Role.ADMINISTRATOR}),
                    telegram_user_id=None,
                    created_by=None,
                    now=utc_now(),
                )
                claimed = await session.scalar(
                    update(InstallationBinding)
                    .where(
                        InstallationBinding.id == 1,
                        InstallationBinding.configuration.is_(None),
                        InstallationBinding.version == 1,
                    )
                    .values(identity=identity, version=0)
                    .returning(InstallationBinding.id)
                )
                if claimed is None:
                    raise InstallationError("База уже привязана к другой установке.")
    except (SQLAlchemyError, CommandError, TimeoutError):
        raise InstallationError(
            "Не удалось подготовить схему. Проверьте права пользователя PostgreSQL."
        ) from None
    finally:
        await engine.dispose()
