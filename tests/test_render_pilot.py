from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from aelev_media_engine.job_models import JobState
from aelev_media_engine.render_pilot import measure_start


@pytest.mark.parametrize(
    ("delay", "state", "passed"),
    [
        (20 * 60, JobState.SUCCEEDED, True),
        (25 * 60, JobState.SUCCEEDED, True),
        (25 * 60 + 1, JobState.SUCCEEDED, False),
        (-1, JobState.SUCCEEDED, False),
        (0, JobState.RUNNING, False),
        (None, JobState.QUEUED, False),
    ],
)
def test_measure_start_at_pilot_boundary(delay: int | None, state: JobState, passed: bool) -> None:
    due_at = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    started_at = due_at + timedelta(seconds=delay) if delay is not None else None
    report = measure_start(uuid4(), due_at, started_at, state, int(started_at is not None))
    assert report["start_delay_seconds"] == delay
    assert report["passed"] is passed
