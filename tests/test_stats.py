"""stats.py: reference values, and error rates on simulated days."""

import math
import random
from datetime import date, timedelta

import pytest
from conftest import load_api_module

stats = load_api_module().stats

DAYS = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(200)]


def _days(values, start=0):
    return dict(zip(DAYS[start:], values))


def _similar_days(rng, n, phi):
    """Consecutive days correlated by phi, mean 0, SD 1."""
    values = [rng.gauss(0, 1)]
    while len(values) < n:
        values.append(phi * values[-1] + math.sqrt(1 - phi * phi) * rng.gauss(0, 1))
    return values


@pytest.mark.parametrize("confidence, df, expected", [(0.95, 1, 12.7062), (0.95, 12, 2.1788), (0.90, 5, 2.0150)])
def test_t_critical_matches_published_tables(confidence, df, expected):
    assert stats.t_critical(confidence, df) == pytest.approx(expected, abs=1e-4)


def test_independent_days_give_the_ordinary_t_test():
    # Textbook pooled two-sample t: means 3 and 6, both variances 2.5, n = 5.
    c = stats.compare_days(_days([4, 5, 6, 7, 8]), _days([1, 2, 3, 4, 5], start=50))
    margin = 2.3060 * math.sqrt(2.5 * 2 / 5)
    assert c.difference == 3
    assert c.ci95 == pytest.approx((3 - margin, 3 + margin), abs=1e-3)
    assert c.p_value == pytest.approx(0.0171, abs=1e-4)


def test_similar_days_widen_the_interval():
    group, baseline = _days([4, 5, 6, 7, 8], start=5), _days([1, 2, 3, 4, 5])
    widths = [c.ci95[1] - c.ci95[0] for c in (stats.compare_days(group, baseline, phi) for phi in (0, 0.3, 0.6))]
    assert widths[0] < widths[1] < widths[2]


def test_a_change_needs_both_size_and_certainty():
    make = stats.Comparison
    assert make(1.0, 0.5, 0.01, (0.3, 1.7), (0.4, 1.6)).verdict() == "higher"
    assert make(-1.0, 0.5, 0.01, (-1.7, -0.3), (-1.6, -0.4)).verdict() == "lower"
    assert make(1.0, 0.5, 0.20, (-0.5, 2.5), (-0.2, 2.2)).verdict() == "inconclusive"
    # Certain but too small to matter.
    assert make(0.2, 0.5, 0.01, (0.1, 0.3), (0.12, 0.28)).verdict() == "same"
    assert make(1.0, 0.5, 0.01, (0.3, 1.7), (0.4, 1.6)).verdict(p_value=0.2) == "inconclusive"


def test_too_few_days_are_inconclusive():
    assert stats.compare_days(_days([9]), _days([1, 2, 3], start=5)).verdict() == "inconclusive"


def test_constant_days():
    same = stats.compare_days(_days([5] * 7, start=7), _days([5] * 7))
    assert same.verdict() == "same"
    assert stats.compare_days(_days([6] * 7, start=7), _days([5] * 7)).verdict() == "higher"


@pytest.mark.parametrize("phi", [0.0, 0.3, 0.5])
def test_false_change_rate_on_unchanging_days(phi):
    """A week against the week before, with 60 earlier days to learn from.
    The rule this replaced called 39-61% of these a change."""
    rng, runs, changed, old_rule = random.Random(7), 400, 0, 0
    for _ in range(runs):
        x = _similar_days(rng, 74, phi)
        group, baseline, earlier = _days(x[67:], 67), _days(x[60:67], 60), _days(x[:60])
        c = stats.compare_days(group, baseline, stats.lag1_autocorrelation([group, baseline, earlier]))
        changed += c.verdict() in ("higher", "lower")
        old_rule += abs(c.difference) >= c.smallest_worthwhile_change
    assert changed / runs < 0.10
    assert old_rule / runs > 0.30


def test_real_changes_are_still_found():
    rng, runs, found = random.Random(8), 200, 0
    for _ in range(runs):
        x = _similar_days(rng, 74, 0.3)
        group, baseline, earlier = _days([v + 1 for v in x[46:]], 46), _days(x[18:46], 18), _days(x[:18])
        c = stats.compare_days(group, baseline, stats.lag1_autocorrelation([group, baseline, earlier]))
        found += c.verdict() == "higher"
    assert found / runs > 0.6  # one SD, 28 days against 28


def test_false_discovery_rate_adjustment():
    # Benjamini & Hochberg by hand: p * n / rank, made monotonic.
    assert stats.adjust_p_values([0.01, 0.04, 0.03, 0.20]) == pytest.approx([0.04, 0.16 / 3, 0.16 / 3, 0.20])
    assert stats.adjust_p_values([]) == []


def test_correlation_lag_direction_and_reference_interval():
    a = _days([3, 1, 4, 1, 5, 9, 2, 6, 5, 3])
    b = {(date.fromisoformat(d) + timedelta(days=2)).isoformat(): v for d, v in a.items()}
    assert stats.correlate_days(a, b, lag_days=2).r == pytest.approx(1.0)
    # Fisher interval for r = 0.5, n = 28: tanh(atanh(0.5) -/+ 1.96 / 5).
    rng = random.Random(1)
    c = stats.correlate_days(_days([rng.random() for _ in range(28)]), _days([rng.random() for _ in range(28)]))
    assert c.ci95[0] == pytest.approx(math.tanh(math.atanh(c.r) - 1.96 / 5), abs=1e-3)


def test_correlation_needs_pairs_and_variation():
    assert stats.correlate_days(_days([1, 2, 3]), _days([1, 2, 3])) is None
    assert stats.correlate_days(_days([5] * 9), _days(range(9))) is None


def test_slowly_drifting_series_are_not_called_related():
    rng, runs, found = random.Random(9), 300, 0
    for _ in range(runs):
        a, b = _days(_similar_days(rng, 60, 0.7)), _days(_similar_days(rng, 60, 0.7))
        phi = stats.lag1_autocorrelation([a]) * stats.lag1_autocorrelation([b])
        found += stats.correlate_days(a, b, 0, phi).p_value < stats.ALPHA
    assert found / runs < 0.10
