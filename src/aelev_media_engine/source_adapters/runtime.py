from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import aelev_media_engine.source_adapters as package
from aelev_media_engine.adapter_discovery import discover_components
from aelev_media_engine.security.access import Principal
from aelev_media_engine.source_adapters.contracts import Fetch, SourceBatch
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceDraft

DEFAULT_POLL_SECONDS = 3600
_INSTALLED_PATH = tuple(package.__path__)


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    id: UUID
    adapter: str
    external_id: str
    url: str
    cursor: str | None
    policy_version: int
    may_store: bool


class FetchFactory(Protocol):
    def __call__(
        self,
        provider: str,
        account: str,
        origin: str,
        content_types: tuple[str, ...],
        *,
        before_request: Callable[[], Awaitable[None]] | None = None,
        adapter_headers: tuple[str, ...] = (),
    ) -> Fetch: ...


@dataclass(frozen=True, slots=True)
class SourceTransport:
    fetch_for: FetchFactory
    clock: Callable[[], datetime]


type Reader = Callable[
    [SourceSnapshot, async_sessionmaker[AsyncSession], SourceTransport], Awaitable[SourceBatch]
]
type ProbeContent = Callable[[Fetch, str], Awaitable[SourceBatch]]
type FindAddress = Callable[[str], SourceDraft | None]
type ProbeAddress = Callable[[SourceDraft, SourceTransport], Awaitable[bool]]
type VerifyEvidence = Callable[[Source, dict[str, object], str], bool]
type VerifyForward = Callable[[Source, dict[str, object], str, str], bool]
type RepositoryAddress = Callable[[str], tuple[str, str, str]]
type ReadPhoto = Callable[[str], Awaitable[tuple[bytes, str] | None]]


@dataclass(frozen=True, slots=True)
class OriginalPhotoReader:
    accepts: Callable[[str], bool]
    read: ReadPhoto


@dataclass(frozen=True, slots=True)
class RepositoryLocation:
    adapter: str
    owner: str
    name: str
    url: str


class ResolveRepository(Protocol):
    async def __call__(
        self,
        owner: str,
        repository: str,
        *,
        sessions: async_sessionmaker[AsyncSession],
        transport: SourceTransport,
    ) -> SourceDraft: ...


class DiscoverRepositories(Protocol):
    async def __call__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        account: str,
        *,
        transport: SourceTransport,
        path: str,
        page: int,
        principal: Principal | None,
    ) -> tuple[list[Source], int | None]: ...


@dataclass(frozen=True, slots=True)
class SourceAdapter:
    key: str
    read: Reader
    poll_seconds: int = DEFAULT_POLL_SECONDS
    poll_id_prefix: str | None = None
    content_types: tuple[str, ...] = ()
    probe_content: ProbeContent | None = None
    read_evidence: ProbeContent | None = None
    find_address: FindAddress | None = None
    probe_address: ProbeAddress | None = None
    verify_evidence: VerifyEvidence | None = None
    verify_forward: VerifyForward | None = None
    binding_required_after_revoke: Callable[[str], bool] | None = None
    accepts_public_probe: Callable[[Source], bool] | None = None
    unverified_message: str | None = None
    find_repository: RepositoryAddress | None = None
    resolve_repository: ResolveRepository | None = None
    discover_repositories: DiscoverRepositories | None = None
    repository_url: Callable[[str], str] | None = None
    public_development_address: Callable[[str], bool] | None = None
    repository_prefix: Callable[[str, str], str] | None = None
    original_photo: OriginalPhotoReader | None = None


def source_adapters() -> dict[str, SourceAdapter]:
    adapters: dict[str, SourceAdapter] = {}
    for module in discover_components(
        package, _INSTALLED_PATH, "AELEV_MEDIA_SOURCE_ADAPTERS_DIR", "sources"
    ):
        adapter = getattr(module, "SOURCE_ADAPTER", None)
        if not isinstance(adapter, SourceAdapter):
            raise ValueError(f"Модуль {module.__name__} не объявляет SOURCE_ADAPTER")
        if adapter.key in adapters:
            raise ValueError(f"Повторяется ключ адаптера источника {adapter.key}")
        adapters[adapter.key] = adapter
    return adapters
