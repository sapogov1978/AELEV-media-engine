from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from aelev_media_engine.editorial.models import MaterialKind
from aelev_media_engine.publication.media_plan import PlanEntry, _space_day


def entry(kind: MaterialKind, instant: datetime | None = None) -> PlanEntry:
    return PlanEntry(
        draft_id=uuid4(),
        kind=kind,
        approval_id=uuid4(),
        destinations=[],
        timing="scheduled" if instant else "forecast",
        scheduled_at=instant,
    )


def test_own_post_keeps_its_time_between_both_queues() -> None:
    zone = ZoneInfo("Europe/Belgrade")
    morning = datetime(2026, 7, 1, 7, tzinfo=zone)
    news = entry(MaterialKind.DEVELOPMENT)
    own = entry(MaterialKind.OWN, morning.replace(hour=14))
    external = entry(MaterialKind.EXTERNAL)
    _space_day(morning.date(), [news, own, external], {}, zone, morning)
    assert [row.scheduled_at for row in (news, own, external)] == [
        morning.replace(hour=h) for h in (10, 14, 18)
    ]


def test_external_deadline_preserves_order_and_space_between_posts() -> None:
    zone = ZoneInfo("Europe/Belgrade")
    morning = datetime(2026, 12, 8, 6, tzinfo=zone)
    news = entry(MaterialKind.DEVELOPMENT)
    external = entry(MaterialKind.EXTERNAL)
    external.expires_at = morning.replace(hour=12)
    _space_day(morning.date(), [news, external], {}, zone, morning)
    assert [news.scheduled_at, external.scheduled_at] == [morning.replace(hour=h) for h in (9, 11)]
