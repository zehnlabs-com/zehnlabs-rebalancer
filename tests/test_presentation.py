"""User-facing timestamp presentation tests."""

from datetime import datetime, timezone

import pytest

from app.presentation import (
    format_action_source,
    format_action_status,
    format_dashboard_time,
    format_eastern_time,
    format_strategy_name,
)
from app.state.models import WorkSource, WorkStatus


def test_eastern_time_distinguishes_winter_and_summer() -> None:
    assert format_eastern_time("2026-11-27T14:35:00.000000Z") == (
        "2026-11-27 09:35 EST (America/New_York)"
    )
    assert format_eastern_time(datetime(2026, 7, 1, 13, 35, tzinfo=timezone.utc)) == (
        "2026-07-01 09:35 EDT (America/New_York)"
    )
    assert format_dashboard_time("2026-11-27T14:35:00.000000Z") == (
        "2026-11-27 09:35"
    )


def test_strategy_slug_fallback_is_readable() -> None:
    assert format_strategy_name("strategy-one") == "Strategy One"
    assert format_strategy_name("etf-income") == "ETF Income"


def test_action_labels_hide_internal_queue_terminology() -> None:
    assert format_action_source(WorkSource.DASHBOARD) == "Requested by you"
    assert format_action_source(WorkSource.RETRY) == "Automatic retry"
    assert format_action_status(WorkStatus.PENDING, WorkSource.DASHBOARD) == "Queued"
    assert format_action_status(WorkStatus.PENDING, WorkSource.SCHEDULED) == "Scheduled"
    assert format_action_status(WorkStatus.RUNNING, WorkSource.DASHBOARD) == "In progress"


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 11, 27, 9, 35), "2026-11-27T14:35:00", "not-a-time"],
)
def test_eastern_time_rejects_naive_or_invalid_values(value: datetime | str) -> None:
    with pytest.raises(ValueError):
        format_eastern_time(value)
