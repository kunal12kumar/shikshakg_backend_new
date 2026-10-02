"""When a notification may be sent: quiet hours and the daily cap, as pure functions of the clock
and the student's time zone, so every edge (midnight, a window that wraps midnight, a bad time zone
name) can be tested without a database."""

from datetime import UTC, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

IST = timezone(timedelta(hours=5, minutes=30))


def zone_for(name: str) -> ZoneInfo | timezone:
    """The student's zone, or India's if the stored name is unusable."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return IST


def local_day_start(now: datetime, tz: ZoneInfo | timezone) -> datetime:
    """Midnight of the student's current local day, as a UTC instant."""
    local = now.astimezone(tz)
    return datetime.combine(local.date(), time.min, tzinfo=tz).astimezone(UTC)


def quiet_until(
    now: datetime, tz: ZoneInfo | timezone, start_hour: int, end_hour: int
) -> datetime | None:
    """None when it is fine to send now; otherwise the UTC instant the quiet window ends.

    The window runs from `start_hour` to `end_hour` local time and may wrap midnight (21 to 7).
    Equal hours mean no quiet window."""
    if start_hour == end_hour:
        return None
    local = now.astimezone(tz)
    hour = local.hour
    wraps = start_hour > end_hour
    in_window = (
        (hour >= start_hour or hour < end_hour) if wraps else (start_hour <= hour < end_hour)
    )
    if not in_window:
        return None
    end_day = local.date()
    if wraps and hour >= start_hour:
        end_day += timedelta(days=1)  # it ends tomorrow morning
    end = datetime.combine(end_day, time(hour=end_hour), tzinfo=tz)
    return end.astimezone(UTC)


def retry_delay(attempts: int) -> timedelta:
    """Backoff after a transient failure: 2, 4, 8, ... minutes, at most an hour."""
    return timedelta(minutes=min(2 ** max(attempts, 1), 60))
