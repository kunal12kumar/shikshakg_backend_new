"""The streak rule as a pure function: which days count, what a missed today means, the longest run,
and how changing the goal changes the answer."""

from datetime import date, timedelta

from app.modules.engagement.streak import compute_streak

TODAY = date(2026, 10, 4)


def days_ago(n: int) -> date:
    return TODAY - timedelta(days=n)


def test_no_activity_is_a_zero_streak_with_a_full_week_ending_today() -> None:
    facts = compute_streak({}, 10, TODAY)
    assert (facts.current_streak, facts.longest_streak, facts.today_done, facts.target) == (0, 0, 0, 10)
    assert [d.date for d in facts.last_7_days] == [days_ago(i) for i in range(6, -1, -1)]
    assert not any(d.active for d in facts.last_7_days)


def test_a_day_counts_only_when_the_goal_is_reached() -> None:
    facts = compute_streak({TODAY: 9, days_ago(1): 10}, 10, TODAY)
    assert facts.current_streak == 1  # yesterday; nine today is not enough
    assert [d.active for d in facts.last_7_days][-2:] == [True, False]


def test_today_not_yet_done_does_not_break_the_run() -> None:
    per_day = {days_ago(1): 12, days_ago(2): 12, days_ago(3): 12}
    assert compute_streak(per_day, 10, TODAY).current_streak == 3
    per_day[TODAY] = 10  # reaching the goal today extends it
    assert compute_streak(per_day, 10, TODAY).current_streak == 4


def test_a_missed_day_ends_the_run_and_the_longest_run_is_remembered() -> None:
    per_day = {days_ago(1): 10, days_ago(2): 10, days_ago(4): 10, days_ago(5): 10, days_ago(6): 10, days_ago(7): 10}
    facts = compute_streak(per_day, 10, TODAY)
    assert (facts.current_streak, facts.longest_streak) == (2, 4)


def test_a_missed_yesterday_resets_the_current_streak_to_zero() -> None:
    facts = compute_streak({days_ago(2): 50, days_ago(3): 50}, 10, TODAY)
    assert (facts.current_streak, facts.longest_streak) == (0, 2)


def test_the_goal_decides_which_days_count() -> None:
    per_day = {days_ago(1): 5, days_ago(2): 5, days_ago(3): 5}
    assert compute_streak(per_day, 5, TODAY).current_streak == 3
    assert compute_streak(per_day, 6, TODAY).current_streak == 0
    assert compute_streak(per_day, 1, TODAY).longest_streak == 3


def test_runs_cross_month_and_year_ends() -> None:
    today = date(2027, 1, 2)
    per_day = {date(2027, 1, 1): 10, date(2026, 12, 31): 10, date(2026, 12, 30): 10}
    facts = compute_streak(per_day, 10, today)
    assert (facts.current_streak, facts.longest_streak) == (3, 3)


def test_the_last_seven_days_carry_their_counts() -> None:
    facts = compute_streak({TODAY: 3, days_ago(6): 40, days_ago(7): 99}, 10, TODAY)
    assert [d.count for d in facts.last_7_days] == [40, 0, 0, 0, 0, 0, 3]
    assert facts.last_7_days[0].active is True
    assert facts.today_done == 3
