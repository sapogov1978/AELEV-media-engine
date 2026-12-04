import json
from typing import cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    request_external,
)


async def request_mastodon_json(
    scope: CredentialScope,
    origin: str,
    path: str,
    credential: CredentialReference | None = None,
    *,
    vault: CredentialVault | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    session: AsyncSession | None = None,
    publication: dict[str, str] | None = None,
    idempotency_key: UUID | None = None,
) -> dict[str, object] | None:
    try:
        response = await request_external(
            scope,
            origin + path,
            credential,
            vault=vault,
            session=session,
            credential_sessions=sessions,
            allowed_origins=(origin,),
            allowed_content_types=("application/json",),
            max_body_bytes=131_072,
            timeout_seconds=5.0,
            max_redirects=0,
            publication_json=json.dumps(publication).encode() if publication is not None else None,
            idempotency_key=idempotency_key,
        )
        if not 200 <= response.status_code < 300:
            return None
        decoded = json.loads(response.body)
    except (ExternalRequestError, SQLAlchemyError, ValueError, RecursionError):
        return None
    return cast(dict[str, object], decoded) if isinstance(decoded, dict) else None
