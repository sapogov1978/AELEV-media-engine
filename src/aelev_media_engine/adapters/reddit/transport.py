import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal, Never, cast
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    request_external,
)

type BridgeOperation = Literal["ready", "publish", "lookup"]

_BRIDGE_PATH = "/external/media-engine/v1"
_BRIDGE_OPERATIONS = frozenset({"ready", "publish", "lookup"})
_ORIGIN = re.compile(
    r"https://([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)-([a-z0-9]{1,20})-external\.devvit\.net/?",
    re.ASCII | re.IGNORECASE,
)
_TOKEN = re.compile(r"devvit_at_[A-Za-z0-9._~+/\-]+={0,2}", re.ASCII)


class RedditError(RuntimeError):
    def __init__(self, status_code: int, *, retry_at: datetime | None = None) -> None:
        self.status_code = status_code
        self.retry_at = retry_at
        super().__init__(f"Reddit HTTP {status_code}")


def installation(value: str) -> tuple[str, str]:
    match = _ORIGIN.fullmatch(value)
    if match is None or len(match[1]) + len(match[2]) + len("--external") > 63:
        raise ValueError("Укажите адрес приложения Devvit в сообществе Reddit")
    app, identifier = match[1].lower(), match[2].lower()
    return f"https://{app}-{identifier}-external.devvit.net", f"t5_{identifier}"


def validate_token(value: SecretStr) -> None:
    token = value.get_secret_value()
    if len(token) > 4096 or not _TOKEN.fullmatch(token):
        raise ValueError("Укажите действующий токен приложения Devvit")


def retry_deadline(headers: Mapping[str, str], now: datetime) -> datetime | None:
    value = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,9}", value):
        return now + timedelta(seconds=max(1, int(value)))
    if not 0 < len(value) < 64:
        return None
    try:
        date = parsedate_to_datetime(value)
        if date.utcoffset() is not None:
            return max(now + timedelta(seconds=1), date.astimezone(UTC))
    except (OverflowError, TypeError, ValueError):
        pass
    return None


def _invalid_json_number(_value: str) -> Never:
    raise ValueError


def _idempotency_key(operation: BridgeOperation, payload: Mapping[str, JsonValue]) -> UUID:
    if operation == "ready":
        return uuid4()
    value = payload.get("attempt_id")
    if isinstance(value, str):
        try:
            key = UUID(value)
            if key.int and str(key) == value:
                return key
        except ValueError:
            pass
    raise ExternalRequestError("invalid_publication_request")


async def request_bridge(
    credential: CredentialReference,
    operation: BridgeOperation,
    payload: Mapping[str, JsonValue],
    *,
    vault: CredentialVault,
    session: AsyncSession | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> dict[str, JsonValue]:
    origin, _ = installation(credential.origin)
    if (
        credential.origin != origin
        or credential.scope.provider != "reddit"
        or credential.scope.operation != "publish"
        or credential.revision is None
    ):
        raise ExternalRequestError("credential_scope")
    if operation not in _BRIDGE_OPERATIONS:
        raise ExternalRequestError("invalid_publication_request")
    try:
        body = json.dumps(dict(payload), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ExternalRequestError("invalid_publication_request") from None
    response = await request_external(
        credential.scope,
        f"{origin}{_BRIDGE_PATH}/{operation}",
        credential,
        vault=vault,
        session=session,
        credential_sessions=sessions,
        allowed_origins=(origin,),
        allowed_content_types=("application/json",),
        max_body_bytes=65_536,
        timeout_seconds=15.0,
        max_redirects=0,
        publication_json=body,
        idempotency_key=_idempotency_key(operation, payload),
    )
    if response.status_code != 200:
        now = utc_now()
        retry_at = retry_deadline(response.headers, now)
        if retry_at is None and response.status_code == 429:
            retry_at = now + timedelta(minutes=1)
        raise RedditError(response.status_code, retry_at=retry_at)
    try:
        decoded = json.loads(response.body, parse_constant=_invalid_json_number)
        if isinstance(decoded, dict):
            return cast(dict[str, JsonValue], decoded)
    except (ValueError, RecursionError):
        pass
    raise ExternalRequestError("unsupported_response")
