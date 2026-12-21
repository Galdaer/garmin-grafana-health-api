"""Has a metric changed? Period-over-period trends and long-window drift."""

import math
import statistics
from datetime import datetime, timedelta
from typing import Literal, NamedTuple, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import BaseModel

import stats

from . import data
from .data import (
    MEASUREMENT_BY_METRIC,
    MetricName,
    PARTIAL_TODAY_METRICS,
    assess_data_quality,
    complete_days,
    local_today,
)
from .web import app


class HealthTrendResponse(BaseModel):
    metric: str
    period_days: int
    current_period: str
    previous_period: str
    current_mean: float
    previous_mean: float
    percent_change: float
    # "inconclusive" = too few or too variable days to tell; not the same as
    # "stable", which means a real change has been ruled out.
    direction: Literal["increasing", "decreasing", "stable", "inconclusive"]
    current_point_count: int
    previous_point_count: int
    is_stale: bool
    is_sparse: bool
    gap_days: Optional[int] = None
    data_quality_note: Optional[str] = None
    smallest_worthwhile_change: Optional[float] = None
    # Likely range (95% confidence interval) of current minus previous mean,
    # in the metric's units. None for VO2 max, which uses fixed thresholds.
    change_ci95_low: Optional[float] = None
    change_ci95_high: Optional[float] = None
    coefficient_of_variation: Optional[float] = None
    # True when the previous (comparison) window is too thin to trust - for
    # example a 90-day request on 91 days of history, where the "previous
    # 90 days" holds a single reading. is_sparse only describes the current
    # window.
    previous_is_sparse: bool = False
    # Only differs from period_days for VO2_max_value, where the requested
    # window is always overridden - see VO2_MAX_TREND_WINDOW_DAYS. None for
    # every other metric (no override happened).
    requested_period_days: Optional[int] = None


# Metrics analyzed on a log scale before computing variability - HRV
# (rMSSD-derived metrics) is right-skewed/non-normal in raw form, and
# nearly all sport-science HRV literature works on ln(HRV) instead
# (Plews et al. 2013, Buchheit). Only avgOvernightHrv is log-transformed
# here - the other metrics in this API (HR, sleep stages, etc.) don't have the same
# established log-normal convention.
LOG_TRANSFORM_METRICS = {"avgOvernightHrv"}

# How far back to look, at least, to learn how alike consecutive days are.
# Two 7-day windows alone are too short to measure it.
AUTOCORRELATION_MIN_DAYS = 74


class MetricComparison(NamedTuple):
    result: stats.Comparison  # in log units for HRV
    percent_difference: float
    smallest_worthwhile_change: Optional[float]  # metric units
    ci95_low: Optional[float]  # metric units, group minus baseline
    ci95_high: Optional[float]


def compare_metric_days(
    metric: str, group: dict[str, float], baseline: dict[str, float], other_days: Optional[dict[str, float]] = None
) -> MetricComparison:
    """Is `group` ({date: value}) really different from `baseline`? The rule
    and its sources are in stats.py. `other_days` are days in neither set,
    used only to measure how alike consecutive days are."""
    group_mean = statistics.fmean(group.values())
    baseline_mean = statistics.fmean(baseline.values())
    percent = round((group_mean - baseline_mean) / abs(baseline_mean) * 100, 2) if baseline_mean else 0.0
    swc = round(stats.SWC_SD_FACTOR * statistics.stdev(baseline.values()), 4) if len(baseline) > 1 else None

    sets = [group, baseline, other_days or {}]
    use_log = metric in LOG_TRANSFORM_METRICS and all(v > 0 for days in sets for v in days.values())
    if use_log:
        sets = [{d: math.log(v) for d, v in days.items()} for days in sets]
    result = stats.compare_days(sets[0], sets[1], stats.lag1_autocorrelation(sets))

    low, high = result.ci95 or (None, None)
    if low is not None and high is not None:
        if use_log:
            # A log difference d is a (exp(d) - 1) relative change.
            low, high = (baseline_mean * (math.exp(bound) - 1) for bound in (low, high))
        low, high = round(low, 2), round(high, 2)
    return MetricComparison(result, percent, swc, low, high)


# VO2max needs different trend handling than every other metric here, per
# sports-science research on detraining and adaptation timescales:
#
# 1. WINDOW: Garmin/Firstbeat updates VO2max ~weekly in small quantized
#    steps, so a 7-day-vs-7-day comparison (this endpoint's normal default)
#    is closer to n=1 than a real trend - meta-analyses of VO2max training
#    studies use 6-13 week interventions, with detectable effects only at
#    2-4+ weeks even for the fastest protocols. 28 days vs the prior 28
#    days gives ~4 real Garmin updates per side and aligns with the
#    fastest physiologically plausible adaptation window. This OVERRIDES
#    whatever period_days the caller requests - a 7-day VO2max trend
#    request would silently be near-meaningless if honored literally.
# 2. THRESHOLD: the generic SWC formula (0.5 * SD of the baseline window)
#    is pathologically over-sensitive for VO2max specifically - it barely
#    varies day to day, so 0.5*SD of a handful of near-identical weekly
#    Garmin estimates is a tiny threshold that flags the device's own
#    quantization noise (44->45->44) as a "trend." Firstbeat's own
#    validation reports ~5% MAPE (~3-5 mL/kg/min absolute error) against
#    lab treadmill testing - real measurement noise on that scale, not
#    week-to-week trend noise. A FIXED absolute threshold sized above
#    quantization noise but below the validated error band is used
#    instead of SWC for this one metric.
# 3. ASYMMETRY: detraining research shows VO2max decline starts within
#    10-15 days and continues losing ~2-3x faster than it's built back
#    (comparable gains typically need 6-13 weeks) - decline gets a SMALLER
#    magnitude threshold (more sensitive) than improvement.
VO2_MAX_TREND_WINDOW_DAYS = 28
VO2_MAX_DECLINE_THRESHOLD = 1.0  # mL/kg/min - smaller/more-sensitive, matches faster detraining timescale
VO2_MAX_IMPROVEMENT_THRESHOLD = 1.75  # mL/kg/min - larger/less-sensitive, matches slower adaptation timescale


# A 7-day trend is nearly always "inconclusive": on simulated data it finds a
# true shift of a full SD about a quarter of the time, a 28-day one three
# times in four (docs/ANALYTICS.md).
TREND_DEFAULT_DAYS = 28


@app.get("/health-trend", response_model=HealthTrendResponse)
def get_health_trend(
    metric: MetricName = Query(..., description="Metric field name to query"),
    period_days: int = Query(TREND_DEFAULT_DAYS, gt=0, le=365, description="Length of each comparison period, in days"),
):
    """Window: last `period_days` (default 28) vs the equal window before it.
    Baseline: the previous window. n: `current_point_count` /
    `previous_point_count` (days with data).

    direction is "increasing" or "decreasing" only when the means differ by
    at least the Smallest Worthwhile Change (0.5 * SD of the previous
    window) AND the 95% confidence interval of the difference
    (change_ci95_low..high) excludes zero. "stable" means a change that big
    has been ruled out. "inconclusive" means the days are too few or too
    variable to say either; don't describe it as a change or as no change.
    Periods shorter than 28 days usually are inconclusive. The interval
    allows for consecutive days being alike. HRV is compared on a log scale.
    Running totals (steps, distance, active calories) end yesterday,
    because today isn't over.

    VO2_max_value is a special case: always a 28-day window, whatever
    period_days says, and fixed thresholds (down at -1.0, up at +1.75
    mL/kg/min) instead of the test above."""
    measurement = MEASUREMENT_BY_METRIC[metric]

    requested_period_days: Optional[int] = None
    if metric == "VO2_max_value" and period_days != VO2_MAX_TREND_WINDOW_DAYS:
        requested_period_days = period_days
        period_days = VO2_MAX_TREND_WINDOW_DAYS

    # One query, split by date, so no day can fall into both windows.
    last_day = local_today() - timedelta(days=1 if metric in PARTIAL_TODAY_METRICS else 0)
    current_start = (last_day - timedelta(days=period_days - 1)).isoformat()
    previous_start = (last_day - timedelta(days=2 * period_days - 1)).isoformat()
    points = complete_days(
        metric, data.query_daily(metric, measurement, max(2 * period_days, AUTOCORRELATION_MIN_DAYS) + 1)
    )
    current_points = [p for p in points if p.date >= current_start]
    previous_points = [p for p in points if previous_start <= p.date < current_start]

    if not current_points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the current {period_days}-day period.")
    if not previous_points:
        raise HTTPException(
            status_code=404,
            detail=f"No data found for {metric} in the previous {period_days}-day period - can't compute a trend without a comparison baseline.",
        )

    current_mean = round(sum(p.value for p in current_points) / len(current_points), 2)
    previous_mean = round(sum(p.value for p in previous_points) / len(previous_points), 2)

    previous_values = [p.value for p in previous_points]
    comparison = compare_metric_days(
        metric,
        {p.date: p.value for p in current_points},
        {p.date: p.value for p in previous_points},
        {p.date: p.value for p in points if p.date < previous_start},
    )
    percent_change = comparison.percent_difference
    coefficient_of_variation: Optional[float] = None
    if len(previous_values) >= 2 and previous_mean != 0:
        coefficient_of_variation = round(statistics.stdev(previous_values) / abs(previous_mean) * 100, 2)

    direction: Literal["increasing", "decreasing", "stable", "inconclusive"]
    if metric == "VO2_max_value":
        # Fixed absolute mL/kg/min threshold (see VO2_MAX_TREND_WINDOW_DAYS
        # comment above) - VO2max's day-to-day variance is too small for
        # 0.5*SD to be a meaningful "real change" bar, it just flags Garmin's
        # own quantization noise. Asymmetric: decline is flagged at a smaller
        # magnitude than improvement, since detraining research shows decline
        # happens faster than comparable gains are built.
        absolute_change = current_mean - previous_mean
        if absolute_change <= -VO2_MAX_DECLINE_THRESHOLD:
            direction = "decreasing"
        elif absolute_change >= VO2_MAX_IMPROVEMENT_THRESHOLD:
            direction = "increasing"
        else:
            direction = "stable"
    else:
        direction = {"higher": "increasing", "lower": "decreasing", "same": "stable"}.get(
            comparison.result.verdict(), "inconclusive"
        )  # type: ignore[assignment]

    is_stale, is_sparse, gap_days, quality_note = assess_data_quality(measurement, current_points, period_days)
    # The same coverage rule, applied to the comparison window: a direction
    # computed against a baseline of one or two readings looks as confident
    # as any other but means very little.
    _, previous_is_sparse, _, _ = assess_data_quality(measurement, previous_points, period_days)
    if previous_is_sparse:
        baseline_note = (
            f"The comparison window has only {len(previous_points)} data point(s) over {period_days} days "
            f"({previous_points[0].date} to {previous_points[-1].date}), so this direction is unreliable - "
            "try a shorter period_days."
        )
        quality_note = f"{quality_note} {baseline_note}" if quality_note else baseline_note

    return HealthTrendResponse(
        metric=metric,
        period_days=period_days,
        current_period=f"{current_points[0].date} to {current_points[-1].date}",
        previous_period=f"{previous_points[0].date} to {previous_points[-1].date}",
        current_mean=current_mean,
        previous_mean=previous_mean,
        percent_change=percent_change,
        direction=direction,
        current_point_count=len(current_points),
        previous_point_count=len(previous_points),
        is_stale=is_stale,
        is_sparse=is_sparse,
        gap_days=gap_days,
        data_quality_note=quality_note,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        change_ci95_low=None if metric == "VO2_max_value" else comparison.ci95_low,
        change_ci95_high=None if metric == "VO2_max_value" else comparison.ci95_high,
        coefficient_of_variation=coefficient_of_variation,
        previous_is_sparse=previous_is_sparse,
        requested_period_days=requested_period_days,
    )


# Long-window, multi-signal drift. Outliers and
# the resting-HR baseline deviation look at single days or 2-day runs; a change that builds
# over weeks slips under both. This compares the last DRIFT_RECENT_DAYS
# mean with a DRIFT_BASELINE_DAYS baseline that ends right before it, for
# several signals at once, and counts how many have moved the "worse" way.
# Size of a shift = (recent mean - baseline mean) / baseline daily SD. A
# signal has drifted when that is at least 0.5 (the Smallest Worthwhile
# Change) and its 95% confidence interval excludes zero: see stats.py. HRV is
# compared in log space (its spread scales with its level), as in readiness.
# Requiring 2+ signals to agree follows Cacheda et al. (Digital Health,
# Aug 2026), where adding steps and sleep deviation to RHR raised F1.
DRIFT_RECENT_DAYS = 7
DRIFT_BASELINE_DAYS = 60
DRIFT_THRESHOLD_SD = stats.SWC_SD_FACTOR
DRIFT_MIN_RECENT_POINTS = 4
DRIFT_MIN_BASELINE_POINTS = 20
DRIFT_MIN_AGREEING_SIGNALS = 2
# metric -> direction that is "worse": +1 higher / -1 lower
DRIFT_SIGNALS: dict[str, int] = {
    "restingHeartRate": +1,
    "avgOvernightHrv": -1,
    "sleepScore": -1,
    "totalSteps": -1,
    "averageRespirationValue": +1,
}


class DriftSignal(BaseModel):
    metric: str
    recent_mean: Optional[float] = None
    baseline_mean: Optional[float] = None
    recent_points: int
    baseline_points: int
    shift_sd: Optional[float] = None  # signed, in baseline SDs (log space for HRV)
    # 95% confidence interval of shift_sd.
    shift_sd_ci95_low: Optional[float] = None
    shift_sd_ci95_high: Optional[float] = None
    direction: Literal["worse", "better", "stable", "inconclusive", "insufficient_data"]


class DriftResponse(BaseModel):
    recent_days: int
    baseline_days: int
    recent_start: str
    baseline_start: str
    baseline_end: str
    threshold_sd: float
    signals: list[DriftSignal]
    worsening_count: int
    improving_count: int
    multi_signal_worsening: bool
    note: str


@app.get("/health-drift", response_model=DriftResponse)
def get_health_drift():
    """Slow, multi-signal drift: compares each of resting HR, overnight HRV
    (log), sleep score, steps and respiration over the LAST 7 DAYS against
    the 60 DAYS BEFORE THAT (baseline_start..baseline_end, non-overlapping).
    shift_sd = (7-day mean - baseline mean) / baseline daily SD. A signal
    has drifted when |shift_sd| >= 0.5 and its 95% confidence interval
    (shift_sd_ci95_low..high) excludes zero, labelled worse/better by each
    signal's own direction (RHR and respiration up = worse; HRV, sleep and
    steps down = worse). "inconclusive" = the days can't settle it, which is
    neither drift nor its absence. Steps (a running daily total) use the 7
    complete days ending yesterday, since today's count is partial.
    multi_signal_worsening is true when 2+ signals drift worse at the same
    time - a single drifting signal is common and usually benign.
    Signals with < 4 recent or < 20 baseline days report insufficient_data.
    Descriptive only: not a diagnosis, and no notification is sent from it."""
    today = datetime.now(ZoneInfo(data.LOCAL_TZ)).date()
    recent_start = today - timedelta(days=DRIFT_RECENT_DAYS - 1)
    baseline_end = recent_start - timedelta(days=1)
    baseline_start = recent_start - timedelta(days=DRIFT_BASELINE_DAYS)
    total_days = DRIFT_RECENT_DAYS + DRIFT_BASELINE_DAYS

    signals: list[DriftSignal] = []
    for metric, worse_dir in DRIFT_SIGNALS.items():
        shift_days = 1 if metric in PARTIAL_TODAY_METRICS else 0
        r_start = recent_start - timedelta(days=shift_days)
        r_end = today - timedelta(days=shift_days)
        b_start = baseline_start - timedelta(days=shift_days)
        b_end = baseline_end - timedelta(days=shift_days)
        points = data.query_daily(metric, MEASUREMENT_BY_METRIC[metric], total_days + shift_days)
        recent = {p.date: p.value for p in points if str(r_start) <= p.date <= str(r_end)}
        baseline = {p.date: p.value for p in points if str(b_start) <= p.date <= str(b_end)}
        if len(recent) < DRIFT_MIN_RECENT_POINTS or len(baseline) < DRIFT_MIN_BASELINE_POINTS:
            signals.append(DriftSignal(
                metric=metric, recent_points=len(recent), baseline_points=len(baseline),
                direction="insufficient_data",
            ))
            continue
        result = compare_metric_days(metric, recent, baseline).result
        verdict = result.verdict()
        direction: Literal["worse", "better", "stable", "inconclusive"]
        if verdict in ("higher", "lower"):
            direction = "worse" if result.difference * worse_dir > 0 else "better"
        else:
            direction = "stable" if verdict == "same" else "inconclusive"
        # In units of the baseline SD; 0 when the baseline never varied.
        sd = result.smallest_worthwhile_change / stats.SWC_SD_FACTOR
        shift, low, high = (
            round(value / sd, 3) if sd > 0 else 0.0 for value in (result.difference, *(result.ci95 or (0.0, 0.0)))
        )
        signals.append(DriftSignal(
            metric=metric,
            recent_mean=round(statistics.fmean(recent.values()), 2),
            baseline_mean=round(statistics.fmean(baseline.values()), 2),
            recent_points=len(recent),
            baseline_points=len(baseline),
            shift_sd=shift,
            shift_sd_ci95_low=low,
            shift_sd_ci95_high=high,
            direction=direction,
        ))

    worse = [sig for sig in signals if sig.direction == "worse"]
    better = [sig for sig in signals if sig.direction == "better"]
    multi = len(worse) >= DRIFT_MIN_AGREEING_SIGNALS
    if multi:
        note = (
            f"{len(worse)} signals have drifted the unfavourable way over the last {DRIFT_RECENT_DAYS} days "
            f"versus the {DRIFT_BASELINE_DAYS} days before: " + ", ".join(sig.metric for sig in worse)
            + ". Several signals shifting together is more meaningful than one; worth watching, not a diagnosis."
        )
    elif worse:
        note = f"Only {worse[0].metric} has drifted unfavourably; a single drifting signal is common."
    else:
        unclear = [sig.metric for sig in signals if sig.direction == "inconclusive"]
        note = "No clear unfavourable drift in any signal."
        if unclear:
            note += " Too variable to say either way: " + ", ".join(unclear) + "."

    return DriftResponse(
        recent_days=DRIFT_RECENT_DAYS,
        baseline_days=DRIFT_BASELINE_DAYS,
        recent_start=str(recent_start),
        baseline_start=str(baseline_start),
        baseline_end=str(baseline_end),
        threshold_sd=DRIFT_THRESHOLD_SD,
        signals=signals,
        worsening_count=len(worse),
        improving_count=len(better),
        multi_signal_worsening=multi,
        note=note,
    )
