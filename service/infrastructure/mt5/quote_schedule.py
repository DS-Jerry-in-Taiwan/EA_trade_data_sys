"""Validation and live quote state classification for terminal schedules."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def quote_state(schedule, tick, *, connected, now=None, max_age_seconds=30):
    """Return a non-authoritative per-symbol quote state and age evidence."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    received_age = _age(tick.get("received_at") if isinstance(tick, dict) else None, now)
    source_age = _age(tick.get("source_time") if isinstance(tick, dict) else None, now)
    quote_fresh = (
        tick is not None and received_age is not None and source_age is not None
        and received_age <= max_age_seconds and source_age <= max_age_seconds
    )
    if not connected:
        state = "mt5_disconnected"
    elif quote_fresh:
        state = "quote_fresh"
    elif not _in_quote_session(schedule, now):
        state = "market_closed" if _schedule_known(schedule) else "unknown"
    elif tick is None:
        state = "quote_missing"
    else:
        state = "quote_stale"
    return {
        "state": state,
        "schedule_state": schedule.get("state", "unknown") if isinstance(schedule, dict) else "unknown",
        "source_age_seconds": source_age,
        "received_age_seconds": received_age,
    }


def _age(value, now):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return max(0.0, (now - timestamp.astimezone(timezone.utc)).total_seconds())


def _schedule_known(schedule):
    if not isinstance(schedule, dict) or schedule.get("state") != "known":
        return False
    try:
        ZoneInfo(schedule["timezone"])
    except (KeyError, TypeError, ZoneInfoNotFoundError):
        return False
    sessions = schedule.get("sessions")
    return isinstance(sessions, list)


def _in_quote_session(schedule, now):
    if not _schedule_known(schedule):
        return False
    local_now = now.astimezone(ZoneInfo(schedule["timezone"]))
    second = local_now.hour * 3600 + local_now.minute * 60 + local_now.second
    for session in schedule["sessions"]:
        if not isinstance(session, dict):
            return False
        weekday, start, end = (
            session.get("weekday"), session.get("start"), session.get("end")
        )
        if (isinstance(weekday, int) and not isinstance(weekday, bool)
                and isinstance(start, int) and isinstance(end, int)
                and 0 <= weekday <= 6 and 0 <= start < end <= 86400
                and weekday == local_now.weekday() and start <= second < end):
            return True
    return False


__all__ = ["quote_state"]
