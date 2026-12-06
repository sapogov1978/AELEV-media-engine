import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.publication import AudienceReader, AudienceReaders
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.publication.registry import _current_binding, _latest_bindings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AudienceTarget:
    platform: str
    url: str
    credential: str | None


async def audience_targets(session: AsyncSession) -> tuple[AudienceTarget, ...]:
    route = (
        select(ControlRoute.credential_ref)
        .where(
            ControlRoute.destination_id == Destination.id,
            ControlRoute.destination_url == Destination.url,
            ControlRoute.platform_version == Platform.version,
            or_(Platform.adapter_key.is_(None), ControlRoute.adapter_key == Platform.adapter_key),
        )
        .order_by(ControlRoute.version.desc())
        .limit(1)
        .correlate(Platform, Destination)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Platform, Destination, route)
        .join(Destination, Destination.platform_id == Platform.id)
        .where(and_(Platform.enabled, Destination.enabled))
        .order_by(func.lower(Platform.name), Destination.url)
    )
    targets = rows.tuples().all()
    bindings = await _latest_bindings(session, {destination.id for _, destination, _ in targets})
    result = []
    for platform, destination, route_ref in targets:
        if destination.url is None:
            continue
        candidate = bindings.get(destination.id)
        binding = _current_binding(candidate, platform, destination)
        credential = str(binding.credential_id) if binding is not None else None
        if candidate is None:
            credential = route_ref
        result.append(AudienceTarget(platform.name, destination.url, credential))
    return tuple(result)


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
