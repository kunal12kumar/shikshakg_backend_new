"""Quiet hours, the local-day boundary, retry backoff and the notification wording: all pure."""

from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest

from app.modules.notifications import content, policy

IST = policy.IST


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)


# ── quiet hours ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("local_hour", "quiet"),
    [(6, True), (7, False), (12, False), (20, False), (21, True), (23, True), (0, True)],
)
def test_the_default_window_wraps_midnight(local_hour: int, quiet: bool) -> None:
    now = ist(2026, 10, 5, local_hour, 30)
    assert (policy.quiet_until(now, IST, 21, 7) is not None) is quiet


def test_a_quiet_evening_ends_the_next_morning_and_a_quiet_dawn_ends_the_same_morning() -> None:
    evening = policy.quiet_until(ist(2026, 10, 5, 22, 0), IST, 21, 7)
    dawn = policy.quiet_until(ist(2026, 10, 6, 3, 0), IST, 21, 7)
    assert evening == ist(2026, 10, 6, 7, 0).astimezone(UTC)
    assert dawn == ist(2026, 10, 6, 7, 0).astimezone(UTC)


def test_a_window_inside_one_day_and_no_window() -> None:
    assert policy.quiet_until(ist(2026, 10, 5, 13, 0), IST, 12, 14) == ist(
        2026, 10, 5, 14, 0
    ).astimezone(UTC)
    assert policy.quiet_until(ist(2026, 10, 5, 15, 0), IST, 12, 14) is None
    assert policy.quiet_until(ist(2026, 10, 5, 23, 0), IST, 8, 8) is None  # equal hours: none


def test_quiet_hours_follow_the_students_own_time_zone() -> None:
    # 17:00 UTC is 22:30 in India (quiet) but 13:00 in New York (fine).
    moment = utc(2026, 10, 5, 17, 0)
    assert policy.quiet_until(moment, IST, 21, 7) is not None
    assert policy.quiet_until(moment, ZoneInfo("America/New_York"), 21, 7) is None


def test_the_window_end_is_correct_across_a_daylight_saving_change() -> None:
    new_york = ZoneInfo("America/New_York")
    # The night of 2026-11-01 (clocks go back at 02:00): 23:00 on Oct 31 local, quiet until 07:00.
    end = policy.quiet_until(datetime(2026, 10, 31, 23, 0, tzinfo=new_york), new_york, 21, 7)
    assert end is not None
    assert end.astimezone(new_york).hour == 7
    assert end.astimezone(new_york).date() == date(2026, 11, 1)


def test_an_unusable_time_zone_name_falls_back_to_india() -> None:
    assert policy.zone_for("Mars/Base") is policy.IST
    assert policy.zone_for("") is policy.IST
    assert policy.zone_for("Asia/Kolkata").key == "Asia/Kolkata"  # type: ignore[union-attr]


# ── the local day ───────────────────────────────────────────────────────────────────────────────


def test_the_local_day_starts_at_local_midnight() -> None:
    # 23:30 UTC on Oct 5 is 05:00 on Oct 6 in India: that student's day began at 18:30 UTC on Oct 5.
    assert policy.local_day_start(utc(2026, 10, 5, 23, 30), IST) == utc(2026, 10, 5, 18, 30)
    # 17:00 UTC is still Oct 5 in India, whose day began at 18:30 UTC the day before.
    assert policy.local_day_start(utc(2026, 10, 5, 17, 0), IST) == utc(2026, 10, 4, 18, 30)


def test_retry_backoff_doubles_and_stops_at_an_hour() -> None:
    delays = [policy.retry_delay(n) for n in range(0, 9)]
    assert delays[:4] == [timedelta(minutes=m) for m in (2, 2, 4, 8)]
    assert delays[-1] == timedelta(hours=1)
    assert all(a <= b for a, b in pairwise(delays))


# ── wording ─────────────────────────────────────────────────────────────────────────────────────

FACTS = content.EventFacts("SSC CGL", "Tier 1 examination", date(2026, 12, 9), "confirmed")


def test_each_variant_reads_naturally_in_english() -> None:
    assert content.render("en", "new", FACTS) == (
        "New date: SSC CGL",
        "Tier 1 examination: 9 Dec 2026",
    )
    assert content.render("en", "changed", FACTS)[1] == "Tier 1 examination is now 9 Dec 2026"
    assert content.render("en", "t7", FACTS)[0] == "SSC CGL: 7 days to go"
    assert content.render("en", "t1", FACTS)[0] == "SSC CGL: tomorrow"


def test_a_tentative_date_says_so_and_a_cancelled_event_reads_as_cancelled_whatever_the_variant() -> (
    None
):
    tentative = content.EventFacts("SSC CGL", "Tier 1", date(2026, 12, 9), "tentative")
    assert content.render("en", "new", tentative)[1].endswith("(tentative)")
    cancelled = content.EventFacts("SSC CGL", "Tier 1", date(2026, 12, 9), "cancelled")
    for variant in ("new", "changed", "t7", "t1"):
        title, body = content.render("en", variant, cancelled)
        assert title == "Cancelled: SSC CGL"
        assert "cancelled" in body


def test_hindi_uses_hindi_month_names_and_an_unknown_language_falls_back_to_english() -> None:
    title, body = content.render("hi", "new", FACTS)
    assert "दिसंबर" in body
    assert title.startswith("नई तारीख़")
    assert content.render("fr", "new", FACTS) == content.render("en", "new", FACTS)


def test_long_text_is_clipped_to_what_a_lock_screen_shows() -> None:
    long = content.EventFacts("E" * 200, "T" * 500, date(2026, 12, 9), "confirmed")
    title, body = content.render("en", "new", long)
    assert len(title) <= content.MAX_TITLE
    assert len(body) <= content.MAX_BODY
    assert title.endswith("…")


def test_the_text_contains_nothing_personal() -> None:
    title, body = content.render("en", "new", FACTS)
    assert "@" not in title + body


def test_a_rebuilt_plan_notification_names_the_new_date_in_both_languages() -> None:
    facts = content.EventFacts("SSC CGL", "Tier 1", date(2026, 12, 9), "confirmed")
    title, body = content.render("en", "plan", facts)
    assert title == "Study plan updated: SSC CGL"
    assert "9 Dec 2026" in body
    title_hi, body_hi = content.render("hi", "plan", facts)
    assert "दिसंबर" in body_hi
    assert title_hi.startswith("स्टडी प्लान")
