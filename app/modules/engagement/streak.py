"""The streak, as a pure function of how many questions a student answered on each India day.

A day is active when the student answered at least their daily goal in submitted tests (a daily
quiz and an AI practice test are tests too, so they count the same). Today does not break a streak
until the day is over, so a student who has not yet practised today still sees yesterday's run.
Changing the goal changes which past days count: the streak is always the answer to "how many days
in a row did you reach your goal as it stands now".
"""

from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True, slots=True)
class DayActivity:
    date: date
    active: bool
    count: int


@dataclass(frozen=True, slots=True)
class StreakFacts:
    current_streak: int
    longest_streak: int
    last_7_days: list[DayActivity]
    today_done: int
    target: int


def compute_streak(per_day: dict[date, int], target: int, today: date) -> StreakFacts:
    def active(day: date) -> bool:
        return per_day.get(day, 0) >= target

    current = 0
    day = today if active(today) else today - timedelta(days=1)
    while active(day):
        current += 1
        day -= timedelta(days=1)

    longest = run = 0
    previous: date | None = None
    for day in sorted(d for d in per_day if active(d)):
        run = run + 1 if previous is not None and previous + timedelta(days=1) == day else 1
        longest = max(longest, run)
        previous = day

    return StreakFacts(
        current_streak=current,
        longest_streak=max(longest, current),
        last_7_days=[
            DayActivity(day, active(day), per_day.get(day, 0))
            for day in (today - timedelta(days=6 - i) for i in range(7))
        ],
        today_done=per_day.get(today, 0),
        target=target,
    )
