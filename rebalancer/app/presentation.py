"""Shared user-facing presentation helpers."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .state.models import WorkSource, WorkStatus


EASTERN_TIME = ZoneInfo("America/New_York")


def _eastern_time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        if not value.endswith("Z"):
            raise ValueError("Stored execution timestamps must be UTC RFC3339 values ending in Z.")
        try:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        except ValueError as exc:
            raise ValueError("The execution timestamp is invalid.") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("Execution timestamps must be aware datetimes or stored UTC strings.")

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Execution timestamps must include a timezone.")
    return parsed.astimezone(EASTERN_TIME)


def format_eastern_time(value: datetime | str) -> str:
    """Render an aware instant with its full Eastern timezone label."""

    return _eastern_time(value).strftime(
        "%Y-%m-%d %H:%M %Z (America/New_York)"
    )


def format_dashboard_time(value: datetime | str) -> str:
    """Render dashboard time; the persistent footer supplies the timezone."""

    return _eastern_time(value).strftime("%Y-%m-%d %H:%M")


def format_strategy_name(value: str) -> str:
    """Turn a stored Strategy slug into a readable fallback display name."""

    acronyms = {"ai", "etf", "us", "usa"}
    return " ".join(
        part.upper() if part.lower() in acronyms else part.capitalize()
        for part in value.replace("_", "-").split("-")
        if part
    )


def format_action_source(value: WorkSource | str) -> str:
    """Render an internal action source in language meaningful to a user."""

    source = WorkSource(value)
    return {
        WorkSource.DASHBOARD: "Requested by you",
        WorkSource.INITIAL: "Initial setup",
        WorkSource.SCHEDULED: "Schedule",
        WorkSource.RETRY: "Automatic retry",
    }[source]


def format_action_status(
    value: WorkStatus | str,
    source: WorkSource | str,
) -> str:
    """Distinguish queued actions from actions waiting for a scheduled time."""

    status = WorkStatus(value)
    if status == WorkStatus.PENDING:
        return (
            "Scheduled"
            if WorkSource(source) in {WorkSource.SCHEDULED, WorkSource.RETRY}
            else "Queued"
        )
    return {
        WorkStatus.RUNNING: "In progress",
        WorkStatus.COMPLETED: "Finished",
        WorkStatus.CANCELLED: "Cancelled",
        WorkStatus.INTERRUPTED: "Interrupted",
    }[status]
