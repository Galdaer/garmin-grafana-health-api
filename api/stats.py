"""Comparing two sets of days from one person, and correlating two series.

Every "did this change?" answer in api.py comes from here. The rule:

- The smallest change worth noticing (SWC) is 0.5 x the baseline's SD
  (Hopkins 2000; Norman et al. 2003, doi:10.1097/01.MLR.0000062554.74615.4C).
- "changed" needs BOTH a difference at least that big AND a 95% confidence
  interval that excludes zero.
- "same" needs evidence too: the 90% interval must lie inside +/-SWC, which is
  the two one-sided tests (TOST) procedure for equivalence (Lakens et al. 2018,
  doi:10.1177/2515245918770963).
- Anything else is "inconclusive": too few or too variable days to tell.

A size threshold without the interval is what this replaces: averaging 7 noisy
days often moves a mean by 0.5 SD by chance. Magnitude-based inference, the
usual companion of the SWC in sport science, is deliberately not used because
of its false-positive rate (Sainani 2018, doi:10.1249/MSS.0000000000001645).

One person's consecutive days resemble each other, so 7 days carry less
information than 7 independent readings, and an ordinary t-test overstates
certainty. Following the serial t-tests for N-of-1 trials (Tang & Landes 2020,
doi:10.1371/journal.pone.0228077), days are modelled as first-order
autoregressive (AR(1)): the correlation between two days is phi ** (days apart).

Standard library only.
"""

import math
import statistics
from dataclasses import dataclass
from datetime import date
from typing import Literal, Optional

ALPHA = 0.05
SWC_SD_FACTOR = 0.5
# Estimates above this come from level shifts or trends more than from
# day-to-day similarity, and would make every interval uselessly wide.
MAX_AUTOCORRELATION = 0.8
# Fewer consecutive-day pairs than this can't estimate it at all.
MIN_AUTOCORRELATION_PAIRS = 10

Verdict = Literal["higher", "lower", "same", "inconclusive"]


# --- Student's t distribution ---------------------------------------------

def _incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function (continued fraction, Lentz)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):
        return 1 - _incomplete_beta(b, a, 1 - x)
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    tiny = 1e-300
    c, d = 1.0, 1 / max(1 - (a + b) * x / (a + 1), tiny)
    result = d
    for m in range(1, 300):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1 + numerator * d
            d = 1 / (d if abs(d) > tiny else tiny)
            c = 1 + numerator / c
            c = c if abs(c) > tiny else tiny
            result *= c * d
        if abs(c * d - 1) < 1e-12:
            break
    return front * result / a


def t_two_sided_p(t: float, df: float) -> float:
    return _incomplete_beta(df / 2, 0.5, df / (df + t * t))


def t_critical(confidence: float, df: float) -> float:
    """Half-width multiplier of a two-sided interval, e.g. 2.18 for 0.95, 12."""
    target = 1 - confidence
    low, high = 0.0, 1.0
    while t_two_sided_p(high, df) > target:
        high *= 2
    for _ in range(80):
        middle = (low + high) / 2
        if t_two_sided_p(middle, df) > target:
            low = middle
        else:
            high = middle
    return high


# --- Day-to-day similarity --------------------------------------------------

def _ordinals(values: dict[str, float]) -> dict[int, float]:
    return {date.fromisoformat(day).toordinal(): value for day, value in values.items()}


def lag1_autocorrelation(groups: list[dict[str, float]]) -> float:
    """How alike consecutive days are, 0 to MAX_AUTOCORRELATION. Each group of
    days is measured from its own mean, so a real difference between groups
    isn't mistaken for similarity. Corrected for the downward bias of short
    series; negative estimates count as 0, which never narrows an interval."""
    groups = [g for g in groups if len(g) > 1]
    residuals: dict[int, float] = {}
    for group in groups:
        mean = statistics.fmean(group.values())
        residuals.update({day: value - mean for day, value in _ordinals(group).items()})
    pairs = [(value, residuals[day + 1]) for day, value in residuals.items() if day + 1 in residuals]
    n = len(residuals)
    variance = sum(v * v for v in residuals.values()) / n if n else 0.0
    if len(pairs) < MIN_AUTOCORRELATION_PAIRS or variance == 0:
        return 0.0
    phi = sum(x * y for x, y in pairs) / len(pairs) / variance
    k = len(groups)
    # E[estimate] is about phi - (k(1 + phi) + 2 phi) / n
    phi = (phi + k / n) / (1 - min((k + 2) / n, 0.5))
    return min(max(phi, 0.0), MAX_AUTOCORRELATION)


# --- Two groups of days -----------------------------------------------------

@dataclass
class Comparison:
    """`difference` is group minus baseline, in the units passed in."""
    difference: float
    smallest_worthwhile_change: float
    p_value: float
    ci95: Optional[tuple[float, float]]
    ci90: Optional[tuple[float, float]]

    def verdict(
        self, p_value: Optional[float] = None, down: Optional[float] = None, up: Optional[float] = None
    ) -> Verdict:
        """`p_value` replaces this comparison's own when it was adjusted for
        testing several things at once. `down`/`up` replace the SWC."""
        if self.ci95 is None or self.ci90 is None:
            return "inconclusive"
        down = self.smallest_worthwhile_change if down is None else down
        up = self.smallest_worthwhile_change if up is None else up
        if (self.p_value if p_value is None else p_value) < ALPHA:
            if self.difference > 0 and self.difference >= up:
                return "higher"
            if self.difference < 0 and self.difference <= -down:
                return "lower"
        if self.ci90[0] >= -down and self.ci90[1] <= up:
            return "same"
        return "inconclusive"


def compare_days(group: dict[str, float], baseline: dict[str, float], phi: float = 0.0) -> Comparison:
    """Compares the means of two sets of days ({"YYYY-MM-DD": value}), which
    may be back to back, interleaved (weekends) or have gaps: the variance of
    the difference uses the actual distance between every pair of days.
    Assumes both sets vary about equally from day to day."""
    difference = statistics.fmean(group.values()) - statistics.fmean(baseline.values())
    baseline_sd = statistics.stdev(baseline.values()) if len(baseline) > 1 else 0.0
    swc = SWC_SD_FACTOR * baseline_sd
    unknown = Comparison(difference, swc, 1.0, None, None)
    sizes = (len(group), len(baseline))
    if min(sizes) < 2:
        return unknown

    days = sorted([(d, 0) for d in _ordinals(group)] + [(d, 1) for d in _ordinals(baseline)])
    # row[h][i]: sum of the correlations between day i and every day of set h.
    # Correlations under 1e-6 are skipped, which keeps long windows fast.
    row = [[0.0] * len(days), [0.0] * len(days)]
    sum_of_squares = 0.0
    reach = 0 if phi <= 0 else int(math.log(1e-6) / math.log(phi)) + 1
    for i, (day_i, set_i) in enumerate(days):
        row[set_i][i] += 1
        sum_of_squares += 1
        j = i + 1
        while j < len(days) and days[j][0] - day_i <= reach:
            r = phi ** (days[j][0] - day_i)
            row[days[j][1]][i] += r
            row[set_i][j] += r
            sum_of_squares += 2 * r * r
            j += 1
    total = [[sum(row[h][i] for i, (_, s) in enumerate(days) if s == g) for h in (0, 1)] for g in (0, 1)]

    # Expected residual sum of squares, per unit of day-to-day variance. Less
    # than n - 2 when days are alike, because the means absorb more of it.
    trace = sum(sizes[g] - total[g][g] / sizes[g] for g in (0, 1))
    # Satterthwaite degrees of freedom: trace(AR)^2 / trace((AR)^2), where A
    # subtracts each set's mean and R holds the correlations.
    trace_squared = (
        sum_of_squares
        - 2 * sum(sum(v * v for v in row[h]) / sizes[h] for h in (0, 1))
        + sum(total[g][h] ** 2 / (sizes[g] * sizes[h]) for g in (0, 1) for h in (0, 1))
    )
    if trace <= 0 or trace_squared <= 0:
        return unknown
    df = max(trace * trace / trace_squared, 1.0)

    residual_ss = 0.0
    for values in (group.values(), baseline.values()):
        mean = statistics.fmean(values)
        residual_ss += sum((v - mean) ** 2 for v in values)
    design = total[0][0] / sizes[0] ** 2 + total[1][1] / sizes[1] ** 2 - 2 * total[0][1] / (sizes[0] * sizes[1])
    standard_error = math.sqrt(residual_ss / trace * max(design, 0.0))
    if standard_error < 1e-9:  # every day identical within each set
        p_value = 0.0 if abs(difference) > 1e-9 else 1.0
    else:
        p_value = t_two_sided_p(difference / standard_error, df)
    half95, half90 = (t_critical(level, df) * standard_error for level in (0.95, 0.90))
    return Comparison(
        difference, swc, p_value,
        (difference - half95, difference + half95),
        (difference - half90, difference + half90),
    )


def adjust_p_values(p_values: list[float]) -> list[float]:
    """Benjamini & Hochberg (1995) false-discovery-rate adjustment, for when
    one request tests many things and some would look real by luck."""
    order = sorted(range(len(p_values)), key=lambda i: p_values[i], reverse=True)
    adjusted = [1.0] * len(p_values)
    smallest = 1.0
    for position, i in enumerate(order):
        smallest = min(smallest, p_values[i] * len(p_values) / (len(p_values) - position))
        adjusted[i] = smallest
    return adjusted


# --- Correlation ------------------------------------------------------------

@dataclass
class Correlation:
    r: float
    n: int
    p_value: float
    ci95: tuple[float, float]


def correlate_days(
    a: dict[str, float], b: dict[str, float], lag_days: int = 0, phi_product: float = 0.0
) -> Optional[Correlation]:
    """Pearson correlation of a on day D with b on day D + lag_days, or None
    with under 4 shared days or a constant series. Two series that each drift
    slowly correlate by accident, so the sample size is reduced to
    n (1 - phi_a phi_b) / (1 + phi_a phi_b) (Bartlett's correction for AR(1)
    series; see Afyouni et al. 2019, doi:10.1016/j.neuroimage.2019.05.011)."""
    b_by_day = _ordinals(b)
    pairs = [(v, b_by_day[d + lag_days]) for d, v in _ordinals(a).items() if d + lag_days in b_by_day]
    if len(pairs) < 4:
        return None
    try:
        r = statistics.correlation([p[0] for p in pairs], [p[1] for p in pairs])
    except statistics.StatisticsError:
        return None
    n_effective = max(len(pairs) * (1 - phi_product) / (1 + phi_product), 3.5)
    bounded = min(max(r, -0.999999), 0.999999)
    p_value = t_two_sided_p(
        bounded * math.sqrt((n_effective - 2) / (1 - bounded * bounded)), n_effective - 2
    )
    half = statistics.NormalDist().inv_cdf(1 - ALPHA / 2) / math.sqrt(n_effective - 3)
    z = math.atanh(bounded)
    return Correlation(r, len(pairs), p_value, (math.tanh(z - half), math.tanh(z + half)))
