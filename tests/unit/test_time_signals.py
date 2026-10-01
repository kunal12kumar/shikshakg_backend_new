"""Time quadrants, benchmark choice and question-stat arithmetic (no database)."""

from decimal import Decimal

import pytest

from app.modules.analytics.models import BenchmarkSource, TimeSignal
from app.modules.analytics.signals import choose_benchmark, classify
from app.modules.analytics.stats import is_suspicious, rate_of


@pytest.mark.parametrize(
    ("time_ms", "correct", "expected"),
    [
        (10_000, True, TimeSignal.FAST_CORRECT),
        (10_000, False, TimeSignal.FAST_WRONG),
        (10_001, True, TimeSignal.SLOW_CORRECT),
        (90_000, False, TimeSignal.SLOW_WRONG),
        (0, True, TimeSignal.FAST_CORRECT),
    ],
)
def test_the_four_quadrants_and_the_boundary(
    time_ms: int, correct: bool, expected: TimeSignal
) -> None:
    assert classify(time_ms, 10_000, correct=correct) == expected  # exactly on it counts as fast


def test_population_median_is_used_only_with_enough_attempts() -> None:
    thin = choose_benchmark(
        stat_attempts=29, stat_p50_ms=20_000, blueprint_ms=60_000, min_attempts=30
    )
    assert (thin.ms, thin.source) == (60_000, BenchmarkSource.BLUEPRINT)
    enough = choose_benchmark(
        stat_attempts=30, stat_p50_ms=20_000, blueprint_ms=60_000, min_attempts=30
    )
    assert (enough.ms, enough.source) == (20_000, BenchmarkSource.POPULATION)


def test_no_stats_or_no_measured_time_falls_back_to_the_blueprint() -> None:
    none = choose_benchmark(
        stat_attempts=None, stat_p50_ms=None, blueprint_ms=45_000, min_attempts=30
    )
    assert none.source == BenchmarkSource.BLUEPRINT
    unmeasured = choose_benchmark(
        stat_attempts=500, stat_p50_ms=None, blueprint_ms=45_000, min_attempts=30
    )
    assert (unmeasured.ms, unmeasured.source) == (45_000, BenchmarkSource.BLUEPRINT)


def test_the_benchmark_is_never_zero() -> None:
    assert (
        choose_benchmark(stat_attempts=None, stat_p50_ms=None, blueprint_ms=0, min_attempts=30).ms
        == 1
    )


def test_rate_rounds_half_up_to_four_places() -> None:
    assert rate_of(1, 3) == Decimal("0.3333")
    assert rate_of(2, 3) == Decimal("0.6667")
    assert rate_of(0, 7) == Decimal("0.0000")


def test_suspicious_needs_both_enough_attempts_and_a_very_low_rate() -> None:
    low = Decimal("0.05")
    kw = {"min_attempts": 20, "max_correct_rate": Decimal("0.10")}
    assert is_suspicious(20, low, **kw)
    assert not is_suspicious(19, low, **kw)  # too little data to say
    assert not is_suspicious(500, Decimal("0.10"), **kw)  # on the line is not below it
