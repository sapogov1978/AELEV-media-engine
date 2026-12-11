import base64
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Self
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security.access import record_audit
from aelev_media_engine.security.models import Credential

_KEY_VERSION = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DEFAULT_VALUE_BYTES = 65_536
_MAX_VALUE_BYTES = 2 * 1024 * 1024


class CredentialUnavailable(PermissionError):
    def __init__(self) -> None:
        super().__init__("Учётные данные недоступны для операции")


class CredentialConfigurationError(ValueError):
    def __init__(self) -> None:
        super().__init__("Некорректная конфигурация ключей хранилища")


@dataclass(frozen=True)
class CredentialScope:
    provider: str
    account: str
    operation: str

    @classmethod
    def for_hashed_account(cls, provider: str, account: str, operation: str) -> Self:
        return cls(provider, f"v1:{sha256(account.encode()).hexdigest()}", operation)

    def __post_init__(self) -> None:
        for value, limit in ((self.provider, 80), (self.account, 160), (self.operation, 80)):
            if (
                not 0 < len(value) <= limit
                or value.strip() != value
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
            ):
                raise ValueError("Некорректная область учётных данных")


class CredentialVault:
    def __init__(self, keys: Mapping[str, bytes], active_version: str) -> None:
        if active_version not in keys or any(
            _KEY_VERSION.fullmatch(version) is None or len(key) != 32
            for version, key in keys.items()
        ):
            raise CredentialConfigurationError()
        self._keys = {version: AESGCM(key) for version, key in keys.items()}
        self._active_version = active_version

    @classmethod
    def from_environment(cls) -> Self:
        environment = runtime_environment()
        try:
            raw = json.loads(environment["AELEV_MEDIA_CREDENTIAL_KEYS_JSON"])
            active_version = environment["AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY"]
            if not isinstance(raw, dict):
                raise CredentialConfigurationError()
            keys = {
                version: base64.b64decode(encoded, validate=True)
                for version, encoded in raw.items()
            }
        except (KeyError, ValueError, TypeError):
            raise CredentialConfigurationError() from None
        return cls(keys, active_version)

    async def store(
        self,
        session: AsyncSession,
        scope: CredentialScope,
        value: SecretStr,
        *,
        actor_id: UUID | None = None,
        expires_at: datetime | None = None,
        now: datetime | None = None,
        max_value_bytes: int = _DEFAULT_VALUE_BYTES,
    ) -> UUID:
        at = as_utc(now) if now is not None else utc_now()
        record = Credential(
            id=uuid4(),
            provider=scope.provider,
            account=scope.account,
            operation=scope.operation,
            created_at=at,
        )
        self._seal(record, value, at=at, expires_at=expires_at, max_value_bytes=max_value_bytes)
        session.add(record)
        record_audit(
            session, actor_id=actor_id, subject_id=record.id, action="credential.stored", now=at
        )
        await session.flush()
        return record.id

    async def store_or_reuse(
        self,
        session: AsyncSession,
        scope: CredentialScope,
        value: SecretStr,
        *,
        lock_name: str,
        actor_id: UUID,
    ) -> UUID:
        lock = int.from_bytes(sha256(lock_name.encode()).digest()[:8], signed=True)
        await session.execute(select(func.pg_advisory_xact_lock(lock)))
        existing = await session.scalars(
            select(Credential.id).where(
                Credential.provider == scope.provider,
                Credential.account == scope.account,
                Credential.operation == scope.operation,
                Credential.revoked_at.is_(None),
            )
        )
        for credential_id in existing:
            try:
                current = await self.resolve(session, credential_id, scope)
            except CredentialUnavailable:
                continue
            if hmac.compare_digest(
                current.get_secret_value().encode(), value.get_secret_value().encode()
            ):
                return credential_id
        return await self.store(session, scope, value, actor_id=actor_id)

    async def resolve(
        self,
        session: AsyncSession,
        credential_id: UUID,
        scope: CredentialScope,
        *,
        now: datetime | None = None,
        expected_revision: bytes | None = None,
    ) -> SecretStr:
        at = as_utc(now) if now is not None else utc_now()
        record = await self._read(session, credential_id, scope)
        if (
            record.expires_at is not None
            and record.expires_at <= at
            or expected_revision is not None
            and record.nonce != expected_revision
        ):
            raise CredentialUnavailable()
        return self._open(record)

    async def revision(
        self, session: AsyncSession, credential_id: UUID, scope: CredentialScope
    ) -> bytes:
        """Получить версию записи, которую транспорт может повторно проверить при допуске."""
        record = await self._read(session, credential_id, scope)
        if record.nonce is None or (
            record.expires_at is not None and record.expires_at <= utc_now()
        ):
            raise CredentialUnavailable()
        return record.nonce

    async def rotate(
        self,
        session: AsyncSession,
        credential_id: UUID,
        scope: CredentialScope,
        *,
        replacement: SecretStr | None = None,
        expires_at: datetime | None = None,
        actor_id: UUID | None = None,
        now: datetime | None = None,
        max_value_bytes: int = _DEFAULT_VALUE_BYTES,
    ) -> None:
        at = as_utc(now) if now is not None else utc_now()
        record = await self._read(session, credential_id, scope, lock=True)
        if replacement is None:
            if expires_at is not None:
                raise ValueError("Для изменения срока требуется новая учётная запись")
            if record.expires_at is not None and record.expires_at <= at:
                raise CredentialUnavailable()
            replacement = self._open(record)
            expires_at = record.expires_at
        self._seal(
            record, replacement, at=at, expires_at=expires_at, max_value_bytes=max_value_bytes
        )
        record_audit(
            session, actor_id=actor_id, subject_id=record.id, action="credential.rotated", now=at
        )
        await session.flush()

    async def revoke(
        self,
        session: AsyncSession,
        credential_id: UUID,
        scope: CredentialScope,
        *,
        actor_id: UUID | None = None,
        now: datetime | None = None,
    ) -> None:
        at = as_utc(now) if now is not None else utc_now()
        record = await self._read(session, credential_id, scope, lock=True, allow_revoked=True)
        if record.revoked_at is not None:
            return
        record.revoked_at = at
        record.updated_at = at
        record.nonce = None
        record.ciphertext = None
        record_audit(
            session, actor_id=actor_id, subject_id=record.id, action="credential.revoked", now=at
        )
        await session.flush()

    @staticmethod
    async def _read(
        session: AsyncSession,
        credential_id: UUID,
        scope: CredentialScope,
        *,
        lock: bool = False,
        allow_revoked: bool = False,
    ) -> Credential:
        query = select(Credential).where(
            Credential.id == credential_id,
            Credential.provider == scope.provider,
            Credential.account == scope.account,
            Credential.operation == scope.operation,
        )
        if not allow_revoked:
            query = query.where(Credential.revoked_at.is_(None))
        if lock:
            query = query.with_for_update()
        # Учитываем ротацию и отзыв, выполненные другой транзакцией.
        record = await session.scalar(query.execution_options(populate_existing=True))
        if record is None:
            raise CredentialUnavailable()
        return record

    def _seal(
        self,
        record: Credential,
        value: SecretStr,
        *,
        at: datetime,
        expires_at: datetime | None,
        max_value_bytes: int,
    ) -> None:
        try:
            plaintext = value.get_secret_value().encode("utf-8")
        except UnicodeError:
            raise ValueError("Некорректные учётные данные") from None
        if not 0 < len(plaintext) <= max_value_bytes <= _MAX_VALUE_BYTES:
            raise ValueError("Некорректный размер учётных данных")
        expiry = as_utc(expires_at) if expires_at is not None else None
        if expiry is not None and expiry <= at:
            raise ValueError("Срок действия учётных данных истёк")
        nonce = secrets.token_bytes(12)
        record.key_version = self._active_version
        record.expires_at = expiry
        record.updated_at = at
        record.nonce = nonce
        record.ciphertext = self._keys[record.key_version].encrypt(
            nonce, plaintext, self._associated_data(record)
        )

    def _open(self, record: Credential) -> SecretStr:
        key = self._keys.get(record.key_version)
        if key is None or record.nonce is None or record.ciphertext is None:
            raise CredentialUnavailable()
        try:
            value = key.decrypt(record.nonce, record.ciphertext, self._associated_data(record))
            return SecretStr(value.decode("utf-8"))
        except (InvalidTag, UnicodeError, ValueError):
            raise CredentialUnavailable() from None

    @staticmethod
    def _associated_data(record: Credential) -> bytes:
        expires_at = record.expires_at
        return json.dumps(
            [
                "AELEVMediaEngine.credentials.v1",
                str(record.id),
                record.key_version,
                record.provider,
                record.account,
                record.operation,
                as_utc(expires_at).isoformat() if expires_at is not None else None,
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
