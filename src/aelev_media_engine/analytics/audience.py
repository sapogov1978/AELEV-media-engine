import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.publication import AudienceReader, AudienceReaders
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import Destination, Platform, PublicationAccountBinding

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AudienceTarget:
    platform: str
    url: str
    credential: str | None


async def audience_targets(session: AsyncSession) -> tuple[AudienceTarget, ...]:
    binding = (
        select(PublicationAccountBinding.credential_id)
        .where(
            PublicationAccountBinding.destination_id == Destination.id,
            PublicationAccountBinding.destination_url == Destination.url,
            PublicationAccountBinding.adapter_key == Platform.adapter_key,
        )
        .order_by(PublicationAccountBinding.version.desc())
        .limit(1)
        .correlate(Platform, Destination)
        .scalar_subquery()
    )
    route = (
        select(ControlRoute.credential_ref)
        .where(
            ControlRoute.destination_id == Destination.id,
            ControlRoute.destination_url == Destination.url,
            ControlRoute.platform_version == Platform.version,
        )
        .order_by(ControlRoute.version.desc())
        .limit(1)
        .correlate(Platform, Destination)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Platform.name, Destination.url, binding, route)
        .join(Destination, Destination.platform_id == Platform.id)
        .where(and_(Platform.enabled, Destination.enabled))
        .order_by(func.lower(Platform.name), Destination.url)
    )
    return tuple(
        AudienceTarget(name, url, str(credential) if credential is not None else route_ref)
        for name, url, credential, route_ref in rows
        if url is not None
    )


class AudienceOverview:
    def __init__(self, readers: AudienceReaders) -> None:
        self._readers = readers
        self._lock = asyncio.Lock()
        self._last_targets: tuple[AudienceTarget, ...] | None = None
        self._counts: dict[str, int] = {}
        self._last_checked: datetime | None = None
        self._refresh_at = 0.0

    async def _refresh(self, targets: tuple[AudienceTarget, ...]) -> None:
        semaphore = asyncio.Semaphore(4)
        selected: dict[str, AudienceReader] = {}
        for target in targets:
            reader = self._readers.get((target.credential or "", target.url))
            if reader is not None:
                selected.setdefault(target.url, reader)

        async def fetch(url: str) -> tuple[str, int | None]:
            async with semaphore:
                try:
                    return url, await selected[url]()
                except Exception as error:
                    logger.warning(
                        "Не удалось получить число подписчиков (%s)", type(error).__name__
                    )
                    return url, None

        tasks = [asyncio.create_task(fetch(url)) for url in selected]
        self._counts = {}
        if tasks:
            try:
                done, _ = await asyncio.wait(tasks, timeout=12)
                for task in done:
                    url, count = task.result()
                    if count is not None:
                        self._counts[url] = count
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        self._last_targets = targets
        self._last_checked = utc_now() if selected else None
        self._refresh_at = monotonic() + 300

    async def read(self, targets: tuple[AudienceTarget, ...]) -> dict[str, object]:
        async with self._lock:
            if self._last_targets != targets or self._refresh_at <= monotonic():
                await self._refresh(targets)
            groups: dict[str, set[str]] = defaultdict(set)
            for target in targets:
                groups[target.platform].add(target.url)
            return {
                **self._summary({target.url for target in targets}),
                "checked_at": self._last_checked,
                "platforms": [
                    {"name": name, **self._summary(urls)} for name, urls in groups.items()
                ],
            }

    def _summary(self, urls: set[str]) -> dict[str, int | None]:
        counts = [self._counts[url] for url in urls if url in self._counts]
        return {
            "subscribers": sum(counts) if counts else None,
            "measured": len(counts),
            "channels": len(urls),
        }
