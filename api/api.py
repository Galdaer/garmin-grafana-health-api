"""
Stat Check: typed, statistics-aware queries over the
database that garmin-grafana (garmin-fetch-data) writes: InfluxDB 1.x or
PostgreSQL. All database access goes through db.py.

Every analysis compares you with your own history (personal baselines,
Smallest Worthwhile Change, robust z-scores), not with population norms.
Read-only apart from the optional annotation endpoint, which writes to its
own HealthAnnotations measurement.

This is a general wellness tool. It is not a medical device and does not
diagnose, treat or predict any condition. See the README's disclaimer.
"""

import hmac
import importlib
import math
import os
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Literal, NamedTuple, Optional
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

import db
import stats

LOCAL_TZ = os.environ.get("HEALTH_METRICS_TZ", "UTC")

# Optional. When set, every request except /health must carry it (see
# require_api_key).
API_KEY = os.environ.get("HEALTH_API_KEY", "").strip()

# Which measurement each metric field lives in (a table, on PostgreSQL). These
# are the measurement and field names garmin-grafana (garmin-fetch-data) writes.
MEASUREMENT_BY_METRIC = {
    "restingHeartRate": "DailyStats",
    "maxHeartRate": "DailyStats",
    "minHeartRate": "DailyStats",
    "restStressPercentage": "DailyStats",
    "totalSteps": "DailyStats",
    "totalDistanceMeters": "DailyStats",
    "activeKilocalories": "DailyStats",
    "bodyBatteryHighestValue": "DailyStats",
    "bodyBatteryLowestValue": "DailyStats",
    "bodyBatteryAtWakeTime": "DailyStats",
    "sleepTimeSeconds": "SleepSummary",
    "deepSleepSeconds": "SleepSummary",
    "remSleepSeconds": "SleepSummary",
    "lightSleepSeconds": "SleepSummary",
    "sleepScore": "SleepSummary",
    "avgOvernightHrv": "SleepSummary",
    "avgSleepStress": "SleepSummary",
    "averageSpO2Value": "SleepSummary",
    "averageRespirationValue": "SleepSummary",
    "VO2_max_value": "VO2_Max",
    "fitnessAge": "FitnessAge",
}

# Blood pressure logged through POST /heart-vitals and R-R intervals written
# by rr_extractor.py. garmin-grafana itself writes neither.
BP_MEASUREMENT = "HeartVitalsManual"
RR_MEASUREMENT = "HRV_RR_Intervals"

# Metric name -> (field, posture tag) for the logged blood pressure. Both
# postures share field names, so a bare field would average sitting and
# standing readings together.
HEART_VITALS_FIELD_AND_POSTURE = {
    "bp_systolic_sitting": ("systolic", "sitting"),
    "bp_diastolic_sitting": ("diastolic", "sitting"),
    "bp_pulse_sitting": ("pulse", "sitting"),
    "bp_systolic_standing": ("systolic", "standing"),
    "bp_diastolic_standing": ("diastolic", "standing"),
    "bp_pulse_standing": ("pulse", "standing"),
}

# VO2_Max and FitnessAge are written by garmin-fetch-data with a literal
# 00:00:00Z timestamp representing "the summary value for this UTC date" -
# not a real event time. Applying the local-timezone clause to these would
# shift them a full day earlier for anyone west of UTC, so they're bucketed
# in UTC. DailyStats and SleepSummary have real timestamps and DO need
# local-day bucketing (GROUP BY time(1d) defaults to UTC and would
# misattribute overnight data to the wrong calendar day).
UTC_MIDNIGHT_MEASUREMENTS = {"VO2_Max", "FitnessAge", "LifestyleJournal"}

# Expected data cadence per measurement, used for staleness/sparsity checks.
# Garmin measurements sync automatically and should have near-daily
# coverage, so a gap there is a meaningful signal.
EXPECTED_CADENCE_DAYS = {
    "DailyStats": 1,
    "SleepSummary": 1,
    "VO2_Max": 7,  # Garmin computes this roughly weekly, not daily
    "FitnessAge": 1,
    BP_MEASUREMENT: None,  # logged by hand: gaps are normal, no gap checks
}

# How many days old the latest point can be before flagging staleness.
STALENESS_THRESHOLD_DAYS = {
    "DailyStats": 2,
    "SleepSummary": 2,
    "VO2_Max": 14,
    "FitnessAge": 2,
    BP_MEASUREMENT: 14,
}

# Optional extension module, named by HEALTH_API_EXTENSION, for metrics
# beyond garmin-grafana's own: other measurements in the same database,
# a tag-filtered field, or a ratio of two fields (see the README's "Custom
# metrics"). Loaded here, before MetricName fixes the list of valid names.
# It may also define EXTRA_SUMMARY_METRICS for /health-summary.
#   EXTRA_METRICS = {"weight_kg": {"measurement": "Scale"},
#       "left_arm_systolic": {"measurement": "BP", "field": "systolic", "tags": {"arm": "left"}},
#       "fat_to_muscle": {"measurement": "Scale", "ratio": ("fat", "muscle")}}
#   EXTRA_CADENCE_DAYS / EXTRA_STALENESS_DAYS = {"Scale": 14}
EXTENSION = (
    importlib.import_module(os.environ["HEALTH_API_EXTENSION"]) if os.environ.get("HEALTH_API_EXTENSION") else None
)
METRIC_QUERIES: dict[str, dict] = {
    name: {"measurement": BP_MEASUREMENT, "field": field, "tags": {"posture": posture}}
    for name, (field, posture) in HEART_VITALS_FIELD_AND_POSTURE.items()
}
for _name, _spec in METRIC_QUERIES.items():
    MEASUREMENT_BY_METRIC[_name] = _spec["measurement"]
if EXTENSION is not None:
    for _name, _spec in getattr(EXTENSION, "EXTRA_METRICS", {}).items():
        MEASUREMENT_BY_METRIC[_name] = _spec["measurement"]
        METRIC_QUERIES[_name] = _spec
    EXPECTED_CADENCE_DAYS.update(getattr(EXTENSION, "EXTRA_CADENCE_DAYS", {}))
    STALENESS_THRESHOLD_DAYS.update(getattr(EXTENSION, "EXTRA_STALENESS_DAYS", {}))

MetricName = Literal[tuple(MEASUREMENT_BY_METRIC.keys())]  # type: ignore[valid-type]
# Used in the endpoint signature below so FastAPI/Pydantic validates the
# metric name and documents it as an enum in the generated OpenAPI schema,
# instead of a manual `if metric not in ...` check with a plain str type.

app = FastAPI(
    title="Stat Check",
    version="0.2.0",
    description=(
        "Personal-baseline wellness analytics over the database written by garmin-grafana. "
        "Not a medical device; does not diagnose, treat or predict any condition."
    ),
    # operationId = the Python function name (e.g. get_health_readiness),
    # which keeps the MCP tool names generated from this spec short.
    generate_unique_id_function=lambda route: route.name,
)


@app.exception_handler(db.DatabaseError)
def database_error_handler(_request: Request, exc: db.DatabaseError):
    return JSONResponse(status_code=502, content={"detail": exc.detail})


def has_api_key(headers) -> bool:
    """Whether a request carries HEALTH_API_KEY, as "X-API-Key: <key>" or
    "Authorization: Bearer <key>". Always true when no key is configured."""
    if not API_KEY:
        return True
    scheme, _, token = headers.get("authorization", "").partition(" ")
    given = headers.get("x-api-key") or (token.strip() if scheme.lower() == "bearer" else "")
    # As bytes: compare_digest refuses non-ASCII str.
    return hmac.compare_digest(given.encode(), API_KEY.encode())


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """Covers every route, the OpenAPI spec and docs included. /health stays
    open for container health checks; it returns no health data."""
    if request.url.path != "/health" and not has_api_key(request.headers):
        return JSONResponse(status_code=401, content={"detail": "Missing or wrong API key (X-API-Key header)."})
    return await call_next(request)


def local_today() -> date:
    return datetime.now(ZoneInfo(LOCAL_TZ)).date()


def local_date(timestamp: str) -> str:
    """Local calendar day of a stored UTC timestamp: an evening note in New
    York has tomorrow's date in UTC."""
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(ZoneInfo(LOCAL_TZ)).date().isoformat()


class DailyPoint(BaseModel):
    date: str
    value: float


class HealthMetricResponse(BaseModel):
    metric: str
    days: int
    date_from: str
    date_to: str
    point_count: int
    latest: DailyPoint
    mean: float
    min: DailyPoint
    max: DailyPoint
    points: list[DailyPoint]
    is_stale: bool
    is_sparse: bool
    gap_days: Optional[int] = None
    data_quality_note: Optional[str] = None
    long_window_days: Optional[int] = None
    long_window_mean: Optional[float] = None
    long_window_point_count: Optional[int] = None
    # Only populated for restingHeartRate - see classify_resting_hr_range.
    resting_hr_range_note: Optional[str] = None


# Context note only, not a classification: resting HR outside roughly
# 50-100 bpm is outside the range commonly cited for adults (50-60 is common
# in healthy and athletic adults, so a flat <60 cutoff would fire
# constantly for a fit person). Notes <50 or >100, OR a value below the
# wearer's own historical floor within the 50-60 band (a personal baseline that's stably 50-60 shouldn't
# re-flag every single day - same principle as SWC elsewhere in this file,
# applied to an absolute-range check instead of a trend).
def classify_resting_hr_range(latest_value: float, historical_min: float) -> Optional[str]:
    if latest_value < 50:
        return (
            f"{latest_value:.0f} bpm is below 50, under the range commonly cited for adults. Often normal "
            "for athletes; worth mentioning to a clinician if it's unexpected or you feel unwell."
        )
    if latest_value > 100:
        return (
            f"{latest_value:.0f} bpm is above 100, over the range commonly cited for adults at rest. "
            "Worth mentioning to a clinician if it persists."
        )
    if 50 <= latest_value < 60 and latest_value < historical_min:
        return (
            f"{latest_value:.0f} bpm is within the normal-for-many-adults 50-60 range, "
            f"but below your own historical minimum ({historical_min:.0f} bpm) in this window."
        )
    return None


def query_daily(
    metric: str,
    measurement: str,
    days: int,
    offset_days: int = 0,
) -> list[DailyPoint]:
    """Daily means of one metric, oldest first, bucketed by local calendar
    day. offset_days shifts the whole window back in time - offset_days=0
    is "the last `days` days" (used by /health-metric, /health-summary).
    offset_days=days is "the `days`-day period immediately before that"
    (used by /health-trend to compare two equal-length consecutive
    periods)."""
    bucket_tz = "UTC" if measurement in UTC_MIDNIGHT_MEASUREMENTS else LOCAL_TZ
    spec = METRIC_QUERIES.get(metric, {})
    tags = spec.get("tags")
    if "ratio" in spec:
        # Ratio of the two fields' daily means, for days that have both.
        numerator, denominator = spec["ratio"]
        top = dict(db.daily_mean(measurement, numerator, days, offset_days, bucket_tz, tags))
        rows = [
            (day, top[day] / bottom)
            for day, bottom in db.daily_mean(measurement, denominator, days, offset_days, bucket_tz, tags)
            if day in top and bottom
        ]
    else:
        rows = db.daily_mean(measurement, spec.get("field", metric), days, offset_days, bucket_tz, tags)
    return [DailyPoint(date=day, value=round(value, 2)) for day, value in rows]


# Running daily totals: today's value is partial until midnight (e.g. 631
# steps at 8:45 a.m. vs ~5-9k for full days), which would read as a steep
# drop every morning. Anything that compares days leaves today out for these.
# Overnight metrics (sleep score, HRV, respiration, RHR) dated today are
# already complete, so they keep today.
PARTIAL_TODAY_METRICS = {"totalSteps", "totalDistanceMeters", "activeKilocalories"}


def complete_days(metric: str, points: list[DailyPoint]) -> list[DailyPoint]:
    """The points whose day is over, or whose value can't change any more."""
    if metric not in PARTIAL_TODAY_METRICS:
        return points
    today = local_today().isoformat()
    return [p for p in points if p.date < today]


GAP_MIN_CONSECUTIVE_DAYS = 3


def detect_gap(measurement: str, points: list[DailyPoint], days: int) -> Optional[int]:
    """Returns the length (in days) of the longest run of consecutive
    missing calendar dates within the requested window, or None if no gap
    of at least GAP_MIN_CONSECUTIVE_DAYS was found. Only meaningful for
    measurements with a real daily expected cadence (VO2 max updates roughly
    weekly, so it always returns None there). This is distinct from
    is_sparse: a metric can be sparse-but-evenly-scattered (low density,
    but no single long gap) or dense-with-one-big-gap (synced daily
    for weeks, then nothing for 5 days, then resumed) - the same point count
    and even the same coverage ratio can hide either pattern, and they mean
    very different things (device/app issue vs. naturally low cadence).

    Reports THAT a gap exists, not WHY - a gap can also simply mean data
    collection hadn't started yet at the beginning of the requested window
    (e.g. querying 90 days back when data collection has only run for ~17
    days produces a ~73 day "gap" - not a sync failure)."""
    if EXPECTED_CADENCE_DAYS.get(measurement) != 1:
        return None

    present_dates = {p.date for p in points}
    today = datetime.now(ZoneInfo(LOCAL_TZ)).date()
    longest_gap = 0
    current_gap = 0
    for i in range(days):
        check_date = (today - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        if check_date in present_dates:
            current_gap = 0
        else:
            current_gap += 1
            longest_gap = max(longest_gap, current_gap)

    return longest_gap if longest_gap >= GAP_MIN_CONSECUTIVE_DAYS else None


def assess_data_quality(
    measurement: str, points: list[DailyPoint], days: int
) -> tuple[bool, bool, Optional[int], Optional[str]]:
    """Returns (is_stale, is_sparse, gap_days, note). Both is_stale/is_sparse
    checks use per-measurement thresholds, not one blanket rule - daily
    summaries sync near-daily while VO2 max updates roughly weekly, so the
    same coverage ratio means something different for each."""
    # Points carry local dates, so their age is counted in local days too.
    age_days = max((local_today() - date.fromisoformat(points[-1].date)).days, 0)

    staleness_threshold = STALENESS_THRESHOLD_DAYS.get(measurement, 3)
    is_stale = age_days > staleness_threshold

    expected_cadence = EXPECTED_CADENCE_DAYS.get(measurement)
    is_sparse = False
    if expected_cadence is not None:
        expected_points = days / expected_cadence
        coverage_ratio = len(points) / expected_points if expected_points > 0 else 1.0
        is_sparse = coverage_ratio < 0.5
    # Absolute floor regardless of ratio - a metric with weekly-or-sparser
    # expected cadence over a short window can hit 100% "coverage" with just
    # 1 point (confirmed: VO2_max_value over 7 days = 1 expected point, 1
    # actual point, ratio 1.0, not flagged by the ratio check alone even
    # though a single point is too thin for any min/max/trend claim to mean
    # anything). Min/max/mean on 1-2 points are trivially identical to the
    # single value and shouldn't be presented as if they reflect a range.
    if len(points) < 3:
        is_sparse = True

    gap_days = detect_gap(measurement, points, days)

    notes = []
    if is_stale:
        notes.append(f"Latest data point is {age_days} days old - may not reflect current status.")
    if is_sparse:
        notes.append(f"Only {len(points)} data points over {days} requested days - trend/average may be unreliable.")
    if gap_days is not None:
        notes.append(f"There's a {gap_days}-day gap with no data in this period - may indicate a sync issue rather than normal variation.")

    return is_stale, is_sparse, gap_days, " ".join(notes) or None


def build_health_metric_response(
    metric: str, days: int, long_window_days: Optional[int] = None
) -> HealthMetricResponse:
    """Shared logic behind /health-metric and /health-summary - a plain
    function (not the route handler itself) so /health-summary can call it
    directly in-process for each of its key metrics, instead of making N
    separate HTTP round-trips to itself.

    long_window_days is opt-in (default None = skipped, no extra database
    query) - when set, also computes the mean over a longer window (e.g. 60
    days) as a more stable "what's normal for me" baseline than the
    requested `days` window alone can offer. A short window's own mean is
    itself noisy (a 7-day mean can shift meaningfully week to week from
    sampling variance, independent of any real change) - comparing against
    a longer baseline distinguishes "this week differs from last week" from
    "this week differs from my broader normal.\""""
    measurement = MEASUREMENT_BY_METRIC[metric]
    points = query_daily(metric, measurement, days)

    if not points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the last {days} days.")

    # Today's running total is still reported (latest, points), but would
    # drag the mean down and always win the minimum.
    settled = complete_days(metric, points) or points
    values = [p.value for p in settled]
    mean_val = round(sum(values) / len(values), 2)
    # points is ordered ascending by date (db.daily_mean returns them oldest
    # first) - Python's min/max keep the FIRST occurrence on ties,
    # so reverse first to make the MOST RECENT date win ties instead. This
    # matters: two days often tie on integer metrics like resting HR, and
    # different clients would otherwise report different dates for the same
    # tied value.
    reversed_points = list(reversed(settled))
    min_point = min(reversed_points, key=lambda p: p.value)
    max_point = max(reversed_points, key=lambda p: p.value)
    latest = points[-1]

    is_stale, is_sparse, gap_days, quality_note = assess_data_quality(measurement, points, days)

    long_window_mean: Optional[float] = None
    long_window_point_count: Optional[int] = None
    if long_window_days is not None and long_window_days > days:
        long_window_points = query_daily(metric, measurement, long_window_days)
        long_window_points = complete_days(metric, long_window_points) or long_window_points
        if long_window_points:
            long_window_mean = round(sum(p.value for p in long_window_points) / len(long_window_points), 2)
            long_window_point_count = len(long_window_points)
        # If the longer window genuinely has no data, leave both fields
        # None rather than raising - the primary `days`-window result above
        # already succeeded and is a complete, valid response on its own.

    resting_hr_range_note: Optional[str] = None
    if metric == "restingHeartRate":
        resting_hr_range_note = classify_resting_hr_range(latest.value, min_point.value)

    return HealthMetricResponse(
        metric=metric,
        is_stale=is_stale,
        is_sparse=is_sparse,
        gap_days=gap_days,
        data_quality_note=quality_note,
        days=days,
        date_from=points[0].date,
        date_to=latest.date,
        point_count=len(points),
        latest=latest,
        mean=mean_val,
        min=min_point,
        max=max_point,
        points=points,
        long_window_days=long_window_days if long_window_mean is not None else None,
        long_window_mean=long_window_mean,
        long_window_point_count=long_window_point_count,
        resting_hr_range_note=resting_hr_range_note,
    )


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


@app.get("/health-trend", response_model=HealthTrendResponse)
def get_health_trend(
    metric: MetricName = Query(..., description="Metric field name to query"),
    period_days: int = Query(7, gt=0, le=365, description="Length of each comparison period, in days"),
):
    """Window: last `period_days` (default 7) vs the equal window before it.
    Baseline: the previous window. n: `current_point_count` /
    `previous_point_count` (days with data).

    direction is "increasing" or "decreasing" only when the means differ by
    at least the Smallest Worthwhile Change (0.5 * SD of the previous
    window) AND the 95% confidence interval of the difference
    (change_ci95_low..high) excludes zero. "stable" means a change that big
    has been ruled out. "inconclusive" means the days are too few or too
    variable to say either; a 7-day trend usually is, so try 28 days or
    more, and don't describe it as a change or as no change. The interval
    allows for consecutive days being alike. HRV is compared on a log scale.
    Running totals (steps, distance, active calories) end yesterday,
    because today isn't over.

    VO2_max_value is a special case (see VO2_MAX_TREND_WINDOW_DAYS above) -
    always uses a 28-day window regardless of the requested period_days,
    and a fixed asymmetric absolute threshold instead of the test above."""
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
        metric, query_daily(metric, measurement, max(2 * period_days, AUTOCORRELATION_MIN_DAYS) + 1)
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


READINESS_BASELINE_DAYS = 30
# Input weights. Watch resting HR tracks ECG closely, but single-night
# wrist HRV is much less accurate as an absolute number (Sensors, 2026), so
# wrist HRV counts half. On a day with a valid morning chest-strap reading
# (see /health-morning-hrv) AND at least READINESS_CHEST_MIN_BASELINE
# earlier readings in the baseline window, that ECG lnRMSSD replaces wrist
# HRV at full weight. Otherwise (no chest strap, or mornings skipped) wrist
# HRV is used, so nothing breaks.
READINESS_WEIGHT_RHR = 1.0
READINESS_WEIGHT_SLEEP = 1.0
READINESS_WEIGHT_HRV_WRIST = 0.5
READINESS_WEIGHT_HRV_CHEST = 1.0
READINESS_CHEST_MIN_BASELINE = 5


class ReadinessIndexResponse(BaseModel):
    date: str
    readiness_z_score: float
    interpretation: Literal["well_recovered", "typical", "possible_incomplete_recovery"]
    resting_hr_value: float
    resting_hr_z_score: float
    hrv_value: float
    hrv_z_score: float
    sleep_score_value: float
    sleep_score_z_score: float
    baseline_days: int
    baseline_point_count: int
    hrv_source: Literal["wrist_overnight", "chest_strap_morning"] = "wrist_overnight"
    hrv_weight: float = READINESS_WEIGHT_HRV_WRIST
    wrist_hrv_value: Optional[float] = None
    wrist_hrv_z_score: Optional[float] = None
    # True when `date` isn't today, so the score describes an earlier day.
    is_stale: bool = False
    data_quality_note: Optional[str] = None


def _zscore_against_baseline(latest_value: float, baseline_values: list[float], log_transform: bool = False) -> float:
    """baseline_values should NOT include latest_value itself - comparing
    today against a baseline that already includes today would understate
    how unusual today actually is, especially with few baseline points."""
    if log_transform and all(v > 0 for v in baseline_values) and latest_value > 0:
        baseline_values = [math.log(v) for v in baseline_values]
        latest_value = math.log(latest_value)
    mean_val = sum(baseline_values) / len(baseline_values)
    if len(baseline_values) < 2:
        return 0.0
    sd = statistics.stdev(baseline_values)
    if sd == 0:
        return 0.0
    return (latest_value - mean_val) / sd


# Sustained resting-HR deviation from a personal baseline. A single
# elevated day is common noise (a bad night, stress, alcohol); the
# persistence gate (2+ consecutive days at >= 1.5 SD above your own
# baseline) is what separates a sustained shift from one-day noise. The
# approach follows published wearable research on personal resting-HR
# baselines (e.g. Mishra et al. 2020, Nature Biomedical Engineering,
# PMC9020268), but this endpoint only reports a deviation from YOUR OWN
# history - it does not detect, diagnose or predict any condition.
# Respiration (up), steps (down) and sleep score (down) are reported as
# context only; they don't change `flagged`.
# Baseline gap: the baseline ends RHR_DEVIATION_BASELINE_GAP_DAYS before the
# tested days instead of right next to them, so a shift that builds slowly
# over 1-2 weeks can't raise its own baseline and hide itself (Cacheda et
# al., Digital Health, 2026, found a gapped baseline worked better).
RHR_DEVIATION_BASELINE_DAYS = 28
RHR_DEVIATION_BASELINE_GAP_DAYS = 14
RHR_DEVIATION_PERSISTENCE_DAYS = 2
RHR_DEVIATION_RHR_Z_THRESHOLD = 1.5
RHR_DEVIATION_CORROBORATING_Z = 1.0


def _gapped_baseline(points: list[DailyPoint], first_recent_date: str) -> list[float]:
    """Values from the RHR_DEVIATION_BASELINE_DAYS-day window that ends
    RHR_DEVIATION_BASELINE_GAP_DAYS before first_recent_date."""
    first = datetime.strptime(first_recent_date, "%Y-%m-%d").date()
    end = first - timedelta(days=RHR_DEVIATION_BASELINE_GAP_DAYS)  # exclusive
    start = end - timedelta(days=RHR_DEVIATION_BASELINE_DAYS)
    return [p.value for p in points if start <= datetime.strptime(p.date, "%Y-%m-%d").date() < end]


def _corroborating(metric: str, recent_dates: list[str], days: int, direction: int) -> Optional[bool]:
    """True if `metric` deviates from its own gapped baseline by at least
    RHR_DEVIATION_CORROBORATING_Z SD in the "worse" direction (+1 =
    higher is worse, -1 = lower is worse) on any of the recent dates. None
    when there isn't enough data to check (distinct from "checked, normal")."""
    points = query_daily(metric, MEASUREMENT_BY_METRIC[metric], days)
    baseline = _gapped_baseline(points, recent_dates[0])
    check_dates = set(recent_dates)
    if metric in PARTIAL_TODAY_METRICS:
        # today's running total is partial - see PARTIAL_TODAY_METRICS
        check_dates.discard(str(datetime.now(ZoneInfo(LOCAL_TZ)).date()))
    recent = [p for p in points if p.date in check_dates]
    if len(baseline) < 2 or not recent:
        return None
    return any(direction * _zscore_against_baseline(p.value, baseline) >= RHR_DEVIATION_CORROBORATING_Z
               for p in recent)


class BaselineDeviationResponse(BaseModel):
    flagged: bool
    persistence_days_required: int
    consecutive_elevated_days: int
    baseline_days: int
    resting_hr_baseline_mean: Optional[float] = None
    recent_resting_hr_z_scores: list[float]
    recent_resting_hr_values: list[float]
    recent_dates: list[str]
    respiration_corroborating: Optional[bool] = None
    steps_drop_corroborating: Optional[bool] = None
    sleep_score_drop_corroborating: Optional[bool] = None
    baseline_start: Optional[str] = None
    baseline_end: Optional[str] = None
    note: str


@app.get("/health-baseline-deviation", response_model=BaselineDeviationResponse)
def get_health_baseline_deviation():
    """Checks whether restingHeartRate has been elevated (z >= 1.5) above
    this person's own 28-day baseline on each of the last 2 days. The
    baseline window is the 28 days that end 14 full days before the first
    tested day (with today as day 0: days -43 to -16), so a slowly
    building shift can't hide inside it; baseline_start /
    baseline_end report the exact dates and baseline_days the point count.
    When flagged, respiration (up), steps (down) and sleep score (down) are
    each reported as corroborating if any recent day is >= 1 SD from its own
    gapped baseline in that direction - context only, they don't change
    `flagged`. Detailed rationale: consecutive days - see the module comment above for why persistence
    (not a single elevated day) is the key signal, per the cited DETECT
    study methodology. Only the ELEVATED direction is checked. Descriptive
    only: a deviation from your own baseline, not a diagnosis. 404s if there isn't enough data to
    evaluate both the recent window and a real baseline."""
    measurement = MEASUREMENT_BY_METRIC["restingHeartRate"]
    total_days_needed = (
        RHR_DEVIATION_BASELINE_DAYS + RHR_DEVIATION_BASELINE_GAP_DAYS + RHR_DEVIATION_PERSISTENCE_DAYS
    )
    points = query_daily("restingHeartRate", measurement, total_days_needed)

    if len(points) < RHR_DEVIATION_PERSISTENCE_DAYS + 2:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Only {len(points)} restingHeartRate point(s) available - need at least "
                f"{RHR_DEVIATION_PERSISTENCE_DAYS + 2} to evaluate a baseline deviation."
            ),
        )

    # The most recent RHR_DEVIATION_PERSISTENCE_DAYS points are evaluated
    # against a fixed, gapped baseline - NOT one that slides day-by-day
    # (which would let "yesterday's elevated reading" contaminate today's
    # baseline and understate persistence).
    recent_points = points[-RHR_DEVIATION_PERSISTENCE_DAYS:]
    recent_dates = [p.date for p in recent_points]
    baseline_values = _gapped_baseline(points, recent_dates[0])
    first_recent = datetime.strptime(recent_dates[0], "%Y-%m-%d").date()
    baseline_end_date = first_recent - timedelta(days=RHR_DEVIATION_BASELINE_GAP_DAYS + 1)
    baseline_start_date = baseline_end_date - timedelta(days=RHR_DEVIATION_BASELINE_DAYS - 1)

    if len(baseline_values) < 2:
        raise HTTPException(
            status_code=404,
            detail=f"Only {len(baseline_values)} baseline point(s) between {baseline_start_date} and "
            f"{baseline_end_date} - need at least 2 to compute a baseline.",
        )

    baseline_mean = round(sum(baseline_values) / len(baseline_values), 2)

    recent_z_scores = [_zscore_against_baseline(p.value, baseline_values) for p in recent_points]
    consecutive_elevated_days = 0
    for z in reversed(recent_z_scores):
        if z >= RHR_DEVIATION_RHR_Z_THRESHOLD:
            consecutive_elevated_days += 1
        else:
            break

    flagged = consecutive_elevated_days >= RHR_DEVIATION_PERSISTENCE_DAYS

    # Respiration is corroborating context only, per the module comment -
    # None (not False) if there's no respiration data to check at all,
    # distinct from "checked and it wasn't elevated."
    respiration_corroborating: Optional[bool] = None
    steps_drop_corroborating: Optional[bool] = None
    sleep_score_drop_corroborating: Optional[bool] = None
    if flagged:
        respiration_corroborating = _corroborating("averageRespirationValue", recent_dates, total_days_needed, +1)
        steps_drop_corroborating = _corroborating("totalSteps", recent_dates, total_days_needed, -1)
        sleep_score_drop_corroborating = _corroborating("sleepScore", recent_dates, total_days_needed, -1)

    if flagged:
        note = (
            f"Resting heart rate has been elevated ({RHR_DEVIATION_RHR_Z_THRESHOLD}+ SD above "
            f"personal baseline) for {consecutive_elevated_days} consecutive day(s) - a pattern "
            "worth noting alongside how you feel. This is a deviation from your own history, not a "
            "diagnosis or medical advice - if you're concerned about your health, talk to a clinician."
        )
        also = [
            label for label, hit in (
                ("respiration rate is elevated", respiration_corroborating),
                ("steps are down", steps_drop_corroborating),
                ("sleep score is down", sleep_score_drop_corroborating),
            ) if hit
        ]
        if also:
            note += " Over the same days " + ", ".join(also) + ", which corroborates the signal."
    else:
        note = "No sustained resting heart rate elevation detected."

    return BaselineDeviationResponse(
        flagged=flagged,
        persistence_days_required=RHR_DEVIATION_PERSISTENCE_DAYS,
        consecutive_elevated_days=consecutive_elevated_days,
        baseline_days=len(baseline_values),
        resting_hr_baseline_mean=baseline_mean,
        recent_resting_hr_z_scores=[round(z, 3) for z in recent_z_scores],
        recent_resting_hr_values=[p.value for p in recent_points],
        recent_dates=recent_dates,
        respiration_corroborating=respiration_corroborating,
        steps_drop_corroborating=steps_drop_corroborating,
        sleep_score_drop_corroborating=sleep_score_drop_corroborating,
        baseline_start=str(baseline_start_date),
        baseline_end=str(baseline_end_date),
        note=note,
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
    neither drift nor its absence. Steps (a running daily total) use the 7 complete days ending
    yesterday, since today's count is partial. multi_signal_worsening is true when 2+ signals drift worse at
    the same time - a single drifting signal is common and usually benign.
    Signals with < 4 recent or < 20 baseline days report insufficient_data.
    Descriptive only: not a diagnosis, and no notification is sent from it."""
    today = datetime.now(ZoneInfo(LOCAL_TZ)).date()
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
        points = query_daily(metric, MEASUREMENT_BY_METRIC[metric], total_days + shift_days)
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


@app.get("/health-readiness", response_model=ReadinessIndexResponse)
def get_health_readiness():
    """Composite recovery-readiness score for the latest day that has ALL of
    resting HR, HRV and sleep score (`date`; is_stale is true and
    data_quality_note says why when that isn't today): a WEIGHTED mean of z-scores for resting HR (weight 1, sign flipped so lower = better),
    sleep score (weight 1) and HRV, each against that metric's own previous
    30 days (the scored day excluded; baseline_point_count = smallest n). HRV is the
    watch's overnight value at weight 0.5 (wrist HRV is unreliable as an
    absolute number), unless that day has a morning chest-strap reading and at
    least 5 earlier ones exist, in which case that ECG lnRMSSD is used at
    weight 1 (hrv_source says which). readiness_z_score <= -0.5 =
    possible_incomplete_recovery, >= +0.5 = well_recovered, else typical.
    404s if any metric has no data or no day has all three; 422s if fewer than 2 baseline points."""
    inputs: dict[str, tuple[float, float, bool]] = {}  # metric -> (latest, z, flip_sign)
    baseline_point_counts: dict[str, int] = {}
    signals = (
        ("restingHeartRate", True, False),
        ("avgOvernightHrv", False, True),
        ("sleepScore", False, False),
    )

    points_by_metric: dict[str, list[DailyPoint]] = {}
    for metric, _, _ in signals:
        points_by_metric[metric] = query_daily(metric, MEASUREMENT_BY_METRIC[metric], READINESS_BASELINE_DAYS + 1)
        if not points_by_metric[metric]:
            raise HTTPException(status_code=404, detail=f"No data found for {metric} - can't compute readiness without it.")

    # Score one day only. Taking each metric's own latest value would mix
    # days when one of them stops syncing, e.g. today's resting HR with a
    # sleep score from last week.
    shared_dates = set.intersection(*({p.date for p in points} for points in points_by_metric.values()))
    if not shared_dates:
        raise HTTPException(
            status_code=404,
            detail=f"No day in the last {READINESS_BASELINE_DAYS} has all of " + ", ".join(points_by_metric) + ".",
        )
    latest_date = max(shared_dates)

    for metric, flip_sign, log_transform in signals:
        points = points_by_metric[metric]
        latest = next(p for p in points if p.date == latest_date)
        baseline_points = [p for p in points if p.date < latest_date]
        if len(baseline_points) < 2:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Only {len(baseline_points)} baseline point(s) for {metric} before {latest_date} - "
                    "need at least 2 to compute a meaningful baseline."
                ),
            )

        z = _zscore_against_baseline(latest.value, [p.value for p in baseline_points], log_transform=log_transform)
        if flip_sign:
            z = -z
        inputs[metric] = (latest.value, z, flip_sign)
        baseline_point_counts[metric] = len(baseline_points)

    wrist_hrv_value, wrist_hrv_z, _ = inputs["avgOvernightHrv"]
    hrv_value, hrv_z = wrist_hrv_value, wrist_hrv_z
    hrv_source: Literal["wrist_overnight", "chest_strap_morning"] = "wrist_overnight"
    hrv_weight = READINESS_WEIGHT_HRV_WRIST
    try:
        morning = [r for r in collect_morning_hrv(READINESS_BASELINE_DAYS + 1) if r.ln_rmssd is not None]
    except (HTTPException, db.DatabaseError):
        morning = []  # R-R data unavailable - fall back to wrist HRV, never fail readiness
    today_reading = next((r for r in morning if r.date == latest_date), None)
    chest_baseline = [r.ln_rmssd for r in morning if r.date < latest_date and r.ln_rmssd is not None]
    if today_reading is not None and today_reading.ln_rmssd is not None \
            and len(chest_baseline) >= READINESS_CHEST_MIN_BASELINE:
        hrv_z = _zscore_against_baseline(today_reading.ln_rmssd, chest_baseline)  # already log
        hrv_value = today_reading.rmssd_ms or hrv_value
        hrv_source = "chest_strap_morning"
        hrv_weight = READINESS_WEIGHT_HRV_CHEST
        baseline_point_counts["avgOvernightHrv"] = len(chest_baseline)

    weighted = (
        READINESS_WEIGHT_RHR * inputs["restingHeartRate"][1]
        + READINESS_WEIGHT_SLEEP * inputs["sleepScore"][1]
        + hrv_weight * hrv_z
    )
    readiness_z = weighted / (READINESS_WEIGHT_RHR + READINESS_WEIGHT_SLEEP + hrv_weight)

    # Thresholds are the SAME +-0.5 SD Smallest Worthwhile Change convention
    # used elsewhere in this file (Hopkins 2000), applied to a composite
    # z-score instead of a percent-change - a z-score IS already in SD
    # units, so +-0.5 reads directly as "half a personal standard deviation
    # better/worse than typical."
    if readiness_z <= -0.5:
        interpretation: Literal["well_recovered", "typical", "possible_incomplete_recovery"] = "possible_incomplete_recovery"
    elif readiness_z >= 0.5:
        interpretation = "well_recovered"
    else:
        interpretation = "typical"

    today = datetime.now(ZoneInfo(LOCAL_TZ)).date()
    age_days = (today - datetime.strptime(latest_date, "%Y-%m-%d").date()).days
    quality_note: Optional[str] = None
    if age_days > 0:
        missing = [m for m, points in points_by_metric.items() if points[-1].date < str(today)]
        quality_note = f"This is readiness for {latest_date}, {age_days} day(s) ago, not today."
        if missing:
            quality_note += " No reading yet today for: " + ", ".join(missing) + "."

    return ReadinessIndexResponse(
        date=latest_date,
        readiness_z_score=round(readiness_z, 3),
        interpretation=interpretation,
        resting_hr_value=inputs["restingHeartRate"][0],
        resting_hr_z_score=round(inputs["restingHeartRate"][1], 3),
        hrv_value=hrv_value,
        hrv_z_score=round(hrv_z, 3),
        sleep_score_value=inputs["sleepScore"][0],
        sleep_score_z_score=round(inputs["sleepScore"][1], 3),
        baseline_days=READINESS_BASELINE_DAYS,
        baseline_point_count=min(baseline_point_counts.values()),
        hrv_source=hrv_source,
        hrv_weight=hrv_weight,
        wrist_hrv_value=wrist_hrv_value,
        wrist_hrv_z_score=round(wrist_hrv_z, 3),
        is_stale=age_days > 0,
        data_quality_note=quality_note,
    )


class HealthCorrelationResponse(BaseModel):
    metric_a: str
    metric_b: str
    days: int
    matched_point_count: int
    correlation_coefficient: float
    strength: Literal["none", "weak", "moderate", "strong", "very strong"]
    # "none" = no more than a weak relationship; "inconclusive" = can't tell.
    direction: Literal["positive", "negative", "none", "inconclusive"]
    # 95% confidence interval of correlation_coefficient.
    ci95_low: Optional[float] = None
    ci95_high: Optional[float] = None
    is_conclusive: bool = False  # the same-day interval excludes zero
    is_sparse: bool
    data_quality_note: Optional[str] = None
    best_lag_days: Optional[int] = None
    best_lag_correlation_coefficient: Optional[float] = None
    best_lag_matched_point_count: Optional[int] = None
    # Whether the best lag is stronger than luck explains, given how many
    # lags were tried. If false, don't report the lag as a finding.
    best_lag_is_conclusive: Optional[bool] = None
    lags_tested: Optional[int] = None


# Absolute-value bands for describing a Pearson correlation coefficient in
# plain terms - standard rough convention (not a rigid statistical
# standard, but a widely-used rule of thumb), so the LLM doesn't have to
# interpret a raw -0.42 itself.
def classify_correlation_strength(r: float) -> Literal["none", "weak", "moderate", "strong", "very strong"]:
    abs_r = abs(r)
    if abs_r < 0.1:
        return "none"
    if abs_r < 0.3:
        return "weak"
    if abs_r < 0.5:
        return "moderate"
    if abs_r < 0.7:
        return "strong"
    return "very strong"


CORRELATION_MIN_PAIRS = 4  # a confidence interval needs more than 3
# An interval entirely inside +/- this (the "weak" band) rules out anything
# stronger, which is as close to "no relationship" as data can get.
CORRELATION_NEGLIGIBLE_R = 0.3


@app.get("/health-correlation", response_model=HealthCorrelationResponse)
def get_health_correlation(
    metric_a: MetricName = Query(..., description="First metric field name"),
    metric_b: MetricName = Query(..., description="Second metric field name"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
    max_lag_days: int = Query(
        0,
        ge=0,
        le=14,
        description=(
            "If > 0, also test lagged correlations from -max_lag_days to +max_lag_days "
            "(metric_a's value on day D vs metric_b's value on day D+lag) and report "
            "whichever lag maximizes |r|, alongside the same-day (lag=0) result. "
            "Positive best_lag_days means metric_a leads metric_b by that many days."
        ),
    ),
):
    """Window: last `days` (default 30). Baseline: none (pairs dates). n:
    `matched_point_count` (and `best_lag_matched_point_count` for the lag).

    Compute the Pearson correlation between two metrics over the same
    date range, aligned by matching dates (a metric with no reading on a
    given day is simply excluded from that day's pair, not filled with a
    guess). Offloads correlation math onto deterministic code instead of
    asking an LLM to eyeball two lists of numbers and guess whether they
    move together. direction is "inconclusive" when the 95% confidence
    interval (ci95_low..high) includes zero and stronger than weak
    relationships can't be ruled out: then report no relationship either
    way, whatever the coefficient. The interval allows for each metric
    drifting slowly, which makes unrelated series look correlated.

    Same-day correlation (lag=0) can understate a real relationship where
    one metric predicts the OTHER on a later day rather than moving with it
    same-day (e.g. poor sleep/low HRV predicting elevated stress the next
    day, not the same day) - max_lag_days optionally searches for this. The
    best of many lags looks strong by luck alone, so best_lag_is_conclusive
    says whether it survives correction for `lags_tested`."""
    if metric_a == metric_b:
        raise HTTPException(status_code=422, detail="metric_a and metric_b must be different metrics.")

    measurement_a = MEASUREMENT_BY_METRIC[metric_a]
    measurement_b = MEASUREMENT_BY_METRIC[metric_b]
    points_a = complete_days(metric_a, query_daily(metric_a, measurement_a, days))
    points_b = complete_days(metric_b, query_daily(metric_b, measurement_b, days))

    if not points_a:
        raise HTTPException(status_code=404, detail=f"No data found for {metric_a} in the last {days} days.")
    if not points_b:
        raise HTTPException(status_code=404, detail=f"No data found for {metric_b} in the last {days} days.")

    values_by_date_a = {p.date: p.value for p in points_a}
    values_by_date_b = {p.date: p.value for p in points_b}
    shared_dates = sorted(set(values_by_date_a) & set(values_by_date_b))

    if len(shared_dates) < CORRELATION_MIN_PAIRS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(shared_dates)} overlapping date(s) between {metric_a} and {metric_b} "
                f"in the last {days} days - not enough shared data to compute a meaningful correlation."
            ),
        )

    # Two slowly drifting series look correlated by accident, so how alike
    # each one's consecutive days are widens the interval.
    phi_product = stats.lag1_autocorrelation([values_by_date_a]) * stats.lag1_autocorrelation([values_by_date_b])
    same_day = stats.correlate_days(values_by_date_a, values_by_date_b, 0, phi_product)

    # No correlation is computable against a constant series, which is a
    # real, reportable answer, not an error to surface as a 500.
    if same_day is None:
        return HealthCorrelationResponse(
            metric_a=metric_a,
            metric_b=metric_b,
            days=days,
            matched_point_count=len(shared_dates),
            correlation_coefficient=0.0,
            strength="none",
            direction="none",
            is_sparse=len(shared_dates) < 5,
            data_quality_note=f"{metric_a} or {metric_b} had no variance (a constant value) in this period - correlation is undefined.",
        )

    r = round(same_day.r, 3)
    strength = classify_correlation_strength(r)
    is_conclusive = same_day.p_value < stats.ALPHA
    direction: Literal["positive", "negative", "none", "inconclusive"]
    if max(abs(bound) for bound in same_day.ci95) < CORRELATION_NEGLIGIBLE_R and strength == "none":
        direction = "none"
    elif is_conclusive:
        direction = "positive" if r > 0 else "negative"
    else:
        direction = "inconclusive"
    is_sparse = len(shared_dates) < 5
    quality_note = (
        f"Only {len(shared_dates)} overlapping data points - correlation may not be reliable." if is_sparse else None
    )

    best_lag_days: Optional[int] = None
    best_lag_r: Optional[float] = None
    best_lag_n: Optional[int] = None

    best_lag_is_conclusive: Optional[bool] = None
    lags_tested: Optional[int] = None

    if max_lag_days > 0:
        by_lag = {
            lag: stats.correlate_days(values_by_date_a, values_by_date_b, lag, phi_product)
            for lag in sorted(range(-max_lag_days, max_lag_days + 1), key=abs)
        }
        tested = {lag: result for lag, result in by_lag.items() if result is not None}
        # On a tie, the lag closest to the same day.
        best_lag_days = max(tested, key=lambda lag: abs(tested[lag].r))
        best = tested[best_lag_days]
        best_lag_r, best_lag_n = round(best.r, 3), best.n
        lags_tested = len(tested)
        # Bonferroni, over every lag: the best one can have fewer pairs than
        # another, so the smallest p-value isn't necessarily its own.
        best_lag_is_conclusive = best.p_value * lags_tested < stats.ALPHA

    return HealthCorrelationResponse(
        metric_a=metric_a,
        metric_b=metric_b,
        days=days,
        matched_point_count=len(shared_dates),
        correlation_coefficient=r,
        strength=strength,
        direction=direction,
        ci95_low=round(same_day.ci95[0], 3),
        ci95_high=round(same_day.ci95[1], 3),
        is_conclusive=is_conclusive,
        is_sparse=is_sparse,
        data_quality_note=quality_note,
        best_lag_days=best_lag_days,
        best_lag_correlation_coefficient=best_lag_r,
        best_lag_matched_point_count=best_lag_n,
        best_lag_is_conclusive=best_lag_is_conclusive,
        lags_tested=lags_tested,
    )


class OutlierPoint(BaseModel):
    date: str
    value: float
    modified_z_score: float


class HealthOutliersResponse(BaseModel):
    metric: str
    days: int
    point_count: int
    median: float
    mad: float
    outliers: list[OutlierPoint]
    is_sparse: bool
    data_quality_note: Optional[str] = None


MODIFIED_Z_SCORE_THRESHOLD = 3.5  # Iglewicz & Hoaglin's recommended cutoff


def compute_modified_z_scores(values: list[float]) -> tuple[float, float, list[float]]:
    """Modified z-score (Iglewicz & Hoaglin): 0.6745 * (x - median) / MAD,
    where MAD is the median absolute deviation from the median. Robust to
    the same outliers it's trying to detect, unlike a mean/SD-based z-score
    where a single wild point inflates the SD used to judge it - see
    feedback-js-float-equality-variance-check for the same underlying lesson
    (a naive stat can be corrupted by the exact data it's meant to catch)."""
    median = statistics.median(values)
    abs_deviations = [abs(v - median) for v in values]
    mad = statistics.median(abs_deviations)
    if mad == 0:
        # Every value equals the median (or all but a minority do) - can't
        # form a ratio. Report zero scores rather than dividing by zero;
        # a constant series has no meaningful notion of "how many MADs away."
        return median, 0.0, [0.0] * len(values)
    z_scores = [0.6745 * (v - median) / mad for v in values]
    return median, mad, z_scores


@app.get("/health-outliers", response_model=HealthOutliersResponse)
def get_health_outliers(
    metric: MetricName = Query(..., description="Metric field name to query"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
):
    """Window: last `days` (default 30). Baseline: the same window's median
    and MAD; |modified z| > 3.5 is an outlier. n: `point_count`.

    Flag individual data points that are unusual relative to the rest of
    the period, using the modified z-score (median + MAD based), not a
    mean/SD-based z-score. MAD-based detection is robust to the outliers
    themselves - a single extreme reading barely moves a median, but can
    meaningfully inflate a standard deviation, which would make a mean/SD
    z-score under-flag the very point it should catch."""
    measurement = MEASUREMENT_BY_METRIC[metric]
    points = complete_days(metric, query_daily(metric, measurement, days))

    if not points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the last {days} days.")
    if len(points) < 4:
        raise HTTPException(
            status_code=422,
            detail=f"Only {len(points)} data point(s) for {metric} in the last {days} days - need at least 4 to compute meaningful outlier scores.",
        )

    values = [p.value for p in points]
    median, mad, z_scores = compute_modified_z_scores(values)

    outliers = [
        OutlierPoint(date=p.date, value=p.value, modified_z_score=round(z, 3))
        for p, z in zip(points, z_scores)
        if abs(z) > MODIFIED_Z_SCORE_THRESHOLD
    ]
    outliers.sort(key=lambda o: abs(o.modified_z_score), reverse=True)

    is_sparse = len(points) < 7
    quality_note = (
        f"Only {len(points)} data points - outlier detection is less reliable with so few points." if is_sparse else None
    )
    if mad == 0:
        quality_note = ((quality_note + " ") if quality_note else "") + f"{metric} had no variance (a constant value) in this period - outlier detection is undefined."

    return HealthOutliersResponse(
        metric=metric,
        days=days,
        point_count=len(points),
        median=round(median, 2),
        mad=round(mad, 4),
        outliers=outliers,
        is_sparse=is_sparse,
        data_quality_note=quality_note,
    )


# Minimum distinct weekend/weekday occurrences required before a
# weekday-vs-weekend comparison is considered meaningful, not just noise
# from a handful of days. A "weekend effect" in RHR/HRV is a real published
# finding in large wearable cohorts - but with only 1-2 weekends of data, a difference is as likely to
# be sampling noise as a real pattern. Chosen as a real minimum rather than
# the bare "can compute at all" floor used elsewhere (e.g. outliers' 4-point
# floor), since day-of-week comparisons are more sensitive to small-N noise
# than a plain trend/outlier check on the full series.
WEEKEND_PATTERN_MIN_OCCURRENCES = 4


class WeekendPatternResponse(BaseModel):
    metric: str
    days: int
    weekday_mean: float
    weekend_mean: float
    weekday_point_count: int
    weekend_point_count: int
    percent_difference: float
    direction: Literal["higher_on_weekends", "higher_on_weekdays", "no_meaningful_difference", "inconclusive"]
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None


@app.get("/health-weekend-pattern", response_model=WeekendPatternResponse)
def get_health_weekend_pattern(
    metric: MetricName = Query(..., description="Metric field name to query"),
    days: int = Query(60, gt=0, le=730, description="How many days back to query"),
):
    """Window: last `days` (default 60). Baseline: the weekday mean. n:
    `weekday_point_count` / `weekend_point_count`.

    Compares a metric's weekday mean against its weekend mean (Saturday/
    Sunday) over the window, classifying whether there's a real
    weekend-vs-weekday difference. Published wearable-cohort research shows
    a genuine, individually-detectable "weekend effect" in resting HR/HRV
    (systematically different weekday vs weekend patterns, not attributable
    to chance) - this tests for the same pattern in whichever metric is
    requested. Same test as /health-trend: a difference counts only when it
    reaches 0.5 * SD of the weekday values and its 95% confidence interval
    (difference_ci95_low..high, weekend minus weekday) excludes zero;
    "inconclusive" means the days can't settle it. Requires at least
    WEEKEND_PATTERN_MIN_OCCURRENCES distinct weekend AND weekday points -
    below that, a difference is as likely to be small-sample noise as a
    real pattern, so this 422s rather than reporting an unreliable split."""
    measurement = MEASUREMENT_BY_METRIC[metric]
    points = complete_days(metric, query_daily(metric, measurement, days))

    if not points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the last {days} days.")

    weekday_values: dict[str, float] = {}
    weekend_values: dict[str, float] = {}
    for p in points:
        # datetime.weekday(): Monday=0 ... Sunday=6. Saturday=5, Sunday=6.
        if datetime.strptime(p.date, "%Y-%m-%d").weekday() >= 5:
            weekend_values[p.date] = p.value
        else:
            weekday_values[p.date] = p.value

    if len(weekday_values) < WEEKEND_PATTERN_MIN_OCCURRENCES or len(weekend_values) < WEEKEND_PATTERN_MIN_OCCURRENCES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(weekday_values)} weekday and {len(weekend_values)} weekend point(s) for {metric} "
                f"in the last {days} days - need at least {WEEKEND_PATTERN_MIN_OCCURRENCES} of each to compare "
                "reliably."
            ),
        )

    comparison = compare_metric_days(metric, weekend_values, weekday_values)
    direction: Literal["higher_on_weekends", "higher_on_weekdays", "no_meaningful_difference", "inconclusive"] = {
        "higher": "higher_on_weekends", "lower": "higher_on_weekdays", "same": "no_meaningful_difference"
    }.get(comparison.result.verdict(), "inconclusive")  # type: ignore[assignment]

    return WeekendPatternResponse(
        metric=metric,
        days=days,
        weekday_mean=round(statistics.fmean(weekday_values.values()), 2),
        weekend_mean=round(statistics.fmean(weekend_values.values()), 2),
        weekday_point_count=len(weekday_values),
        weekend_point_count=len(weekend_values),
        percent_difference=comparison.percent_difference,
        direction=direction,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
    )


# Sleep-timing regularity - sleep-timing VARIABILITY
# (not just duration) independently predicts health outcomes (SRI/social-
# jetlag literature). Uses SleepIntraday, a measurement none of this file's
# other endpoints touch - every other sleep metric here (sleepTimeSeconds
# etc.) is a duration from SleepSummary's daily mean, discarding the actual
# clock-time boundaries entirely.
#
# Session boundaries (sleep onset / wake time) are derived ENTIRELY from
# SleepIntraday.SleepStageLevel's own point-to-point gaps, NOT from
# SleepSummary's row timestamp, which is unreliable as a wake-time anchor:
# some dates have MULTIPLE SleepSummary rows (~1hr apart, with increasing
# sleepTimeSeconds) that can be either Garmin re-summarizing a finished
# session or genuinely long ongoing sleep. That means NEITHER "trust the earliest
# row" NOR "trust the row with the longest duration" is a safe general
# rule for picking SleepSummary's timestamp - real long sleep and a
# re-summarization artifact can look identical from the summary rows
# alone. Sidestepping the question entirely: a sleep SESSION is defined as
# a maximal run of SleepStageLevel points where consecutive points are
# never more than SLEEP_SESSION_GAP_HOURS apart - wake time is simply the
# LAST point in that run, whatever it is, real extended sleep or not, and
# sleep onset is the FIRST point in that run. SLEEP_SESSION_GAP_HOURS=4 is
# chosen well above the largest normal within-session gap actually observed
# (~2 hours, during a verified long-sleep session) but well
# below the ~20-hour gap that separates two distinct calendar nights.
SLEEP_SESSION_GAP_HOURS = 4
SLEEP_REGULARITY_MIN_NIGHTS = 7


class SleepRegularityResponse(BaseModel):
    days: int
    night_count: int
    wake_time_std_minutes: float
    sleep_onset_std_minutes: float
    mean_wake_time_local: str
    mean_sleep_onset_local: str
    interpretation: Literal["consistent", "somewhat_irregular", "irregular"]


def _minutes_since_local_midnight(dt_utc: datetime) -> float:
    """Converts a UTC datetime to minutes-since-local-midnight, wrapping
    times after midnight (e.g. 1am) to continue past 1440 rather than
    resetting to a small number - a 1am wake time and an 11pm wake time are
    ~2 hours apart, not ~22 hours apart, but naive minutes-since-midnight
    would compute the latter. Anchors "midnight" to whichever day interpretation
    keeps sleep-onset/wake times clustered together for THIS person's
    typical schedule (assumes a normal, non-shift-work sleep pattern
    roughly 9pm-noon local) - times before 3pm local are treated as
    "after midnight," continuing the previous day's clock forward.

    Uses zoneinfo with LOCAL_TZ explicitly, NOT bare .astimezone() - the
    container's system timezone is UTC regardless of HEALTH_METRICS_TZ, so
    .astimezone() with no argument is a no-op here, not a conversion to the
    configured timezone. Every OTHER timezone-sensitive query leaves the
    day bucketing to the database (db.daily_mean), which is why this bug
    didn't already exist elsewhere - this is the first place doing
    timezone math in Python itself."""
    local_dt = dt_utc.astimezone(ZoneInfo(LOCAL_TZ))
    minutes = local_dt.hour * 60 + local_dt.minute
    if local_dt.hour < 15:  # before 3pm local - treat as "still the previous night"
        minutes += 24 * 60
    return minutes


def _detect_sleep_sessions(days: int) -> list[tuple[datetime, datetime]]:
    """Shared by /health-sleep-regularity and /health-body-battery-cycle -
    queries real SleepIntraday.SleepStageLevel transitions and splits them
    into sessions wherever the gap to the next point exceeds
    SLEEP_SESSION_GAP_HOURS. Each session's first/last point are that
    session's sleep onset/wake time. Returns [] if no SleepIntraday data
    exists at all in the window (callers decide whether that's a 404)."""
    stage_points = db.series("SleepIntraday", "SleepStageLevel", since=timedelta(days=days), min_value=0)
    if not stage_points:
        return []

    points = [t for t, _ in stage_points]

    sessions: list[tuple[datetime, datetime]] = []
    session_start = points[0]
    prev_point = points[0]
    for p in points[1:]:
        if (p - prev_point) > timedelta(hours=SLEEP_SESSION_GAP_HOURS):
            sessions.append((session_start, prev_point))
            session_start = p
        prev_point = p
    sessions.append((session_start, prev_point))
    return sessions


@app.get("/health-sleep-regularity", response_model=SleepRegularityResponse)
def get_health_sleep_regularity(
    days: int = Query(30, gt=0, le=180, description="How many days back to query"),
):
    """Computes how consistent sleep onset/wake TIMING is (not duration) -
    the standard deviation of wake time and sleep-onset time, both
    expressed as minutes-since-local-midnight (wrapped for an overnight
    schedule - see _minutes_since_local_midnight). A smaller SD means more
    consistent timing. interpretation bands (not SWC-based, since there's
    no prior-period baseline to compare against here, just an absolute
    consistency measure): <=30min SD = consistent, <=60min = somewhat
    irregular, >60min = irregular - these are a reasonable starting point,
    not a specific literature-sourced cutoff."""
    sessions = _detect_sleep_sessions(days)
    if not sessions:
        raise HTTPException(status_code=404, detail=f"No SleepIntraday stage data found in the last {days} days.")

    if len(sessions) < SLEEP_REGULARITY_MIN_NIGHTS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(sessions)} distinct sleep session(s) in the last {days} days - "
                f"need at least {SLEEP_REGULARITY_MIN_NIGHTS} to compute meaningful regularity."
            ),
        )

    onset_minutes = [_minutes_since_local_midnight(onset) for onset, _ in sessions]
    wake_minutes = [_minutes_since_local_midnight(wake) for _, wake in sessions]

    wake_std = round(statistics.stdev(wake_minutes), 1) if len(wake_minutes) >= 2 else 0.0
    onset_std = round(statistics.stdev(onset_minutes), 1) if len(onset_minutes) >= 2 else 0.0

    worse_std = max(wake_std, onset_std)
    if worse_std <= 30:
        interpretation: Literal["consistent", "somewhat_irregular", "irregular"] = "consistent"
    elif worse_std <= 60:
        interpretation = "somewhat_irregular"
    else:
        interpretation = "irregular"

    def _minutes_to_local_clock(mean_minutes: float) -> str:
        """Formats a mean minutes-since-midnight value back into a
        readable HH:MM, unwrapping the +24h shift applied for post-midnight
        times."""
        wrapped = mean_minutes % (24 * 60)
        return f"{int(wrapped // 60):02d}:{int(wrapped % 60):02d}"

    return SleepRegularityResponse(
        days=days,
        night_count=len(sessions),
        wake_time_std_minutes=wake_std,
        sleep_onset_std_minutes=onset_std,
        mean_wake_time_local=_minutes_to_local_clock(sum(wake_minutes) / len(wake_minutes)),
        mean_sleep_onset_local=_minutes_to_local_clock(sum(onset_minutes) / len(onset_minutes)),
        interpretation=interpretation,
    )


# Threshold-crossing count, inspired by Google's PHIA
# paper (Nature Communications, "Transforming wearable data into personal
# health insights using large language model agents") - their objective-
# query benchmark's canonical example was literally "On how many of the
# last seven days did I exceed 5000 steps?", a query SHAPE none of this
# file's existing endpoints answer: every other endpoint asks "what's the
# trend/outlier/correlation," not "how consistently am I clearing a bar I
# care about" (a step goal, a sleep-duration target, a resting-HR ceiling).
class ThresholdCountResponse(BaseModel):
    metric: str
    days: int
    threshold: float
    direction: Literal["at_least", "at_most"]
    point_count: int
    days_meeting_threshold: int
    percent_meeting_threshold: float
    dates_meeting_threshold: list[str]


@app.get("/health-threshold-count", response_model=ThresholdCountResponse)
def get_health_threshold_count(
    metric: MetricName = Query(..., description="Metric field name to query"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
    threshold: float = Query(..., description="The value to compare each day's reading against"),
    direction: Literal["at_least", "at_most"] = Query(
        "at_least", description="'at_least' counts days >= threshold, 'at_most' counts days <= threshold"
    ),
):
    """Window: last `days` (default 30). Baseline: none (caller's threshold).
    n: `point_count` (days with data), of which `days_meeting_threshold`.

    Counts how many days in the window meet a caller-specified threshold
    - e.g. "how many of the last 30 days was resting HR at most 55" or "how
    many nights did I get at least 7 hours of sleep." Unlike every other
    endpoint here, the threshold is NOT derived from the data itself (no
    baseline/SWC/z-score) - it's a plain literal the caller supplies,
    matching how a person actually thinks about a personal goal or limit
    ("under 55bpm," "at least 7 hours"), not a statistical concept."""
    measurement = MEASUREMENT_BY_METRIC[metric]
    points = query_daily(metric, measurement, days)

    if not points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the last {days} days.")

    if metric in PARTIAL_TODAY_METRICS and points[-1].date == local_today().isoformat() and points[-1].value <= threshold:
        # Today's running total can still pass the threshold, so it's
        # undecided. Once past it, today counts like any other day.
        points = points[:-1]
        if not points:
            raise HTTPException(status_code=404, detail=f"No complete days found for {metric} in the last {days} days.")

    if direction == "at_least":
        matching = [p for p in points if p.value >= threshold]
    else:
        matching = [p for p in points if p.value <= threshold]

    return ThresholdCountResponse(
        metric=metric,
        days=days,
        threshold=threshold,
        direction=direction,
        point_count=len(points),
        days_meeting_threshold=len(matching),
        percent_meeting_threshold=round(len(matching) / len(points) * 100, 1),
        dates_meeting_threshold=[p.date for p in matching],
    )


# Active-vs-rest-day comparison - the second gap surfaced
# by the PHIA paper: their open-ended query benchmark includes "Do I get
# better sleep after exercising?", a query shape none of this file's
# existing endpoints answer. /health-correlation compares two CONTINUOUS
# series to each other; this compares an OUTCOME metric's mean between two
# GROUPS of days (active vs. rest), which is the same statistical shape as
# /health-weekend-pattern (weekday vs. weekend) - reuses that pattern
# (median-split instead of calendar-day-split, SWC-based significance
# instead of a flat percent band) rather than inventing new machinery.
#
# "Active day" is defined RELATIVE TO THIS PERSON'S OWN data (above-median
# activeKilocalories) rather than a fixed calorie threshold - matches the
# personal-baseline philosophy already used by the readiness index and
# baseline-deviation endpoints, since a fixed number wouldn't fit every
# fitness level.
ACTIVE_REST_MIN_DAYS_PER_GROUP = 4  # same reasoning as WEEKEND_PATTERN_MIN_OCCURRENCES


class ActiveRestComparisonResponse(BaseModel):
    outcome_metric: str
    days: int
    lag_days: int
    active_day_threshold_kcal: float
    active_day_count: int
    rest_day_count: int
    active_day_mean: float
    rest_day_mean: float
    percent_difference: float
    direction: Literal["higher_after_active_days", "higher_after_rest_days", "no_meaningful_difference", "inconclusive"]
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None


@app.get("/health-active-rest-comparison", response_model=ActiveRestComparisonResponse)
def get_health_active_rest_comparison(
    outcome_metric: MetricName = Query(..., description="Metric to compare between active and rest days"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
    lag_days: int = Query(
        0, ge=0, le=3, description="0 = same calendar day, 1 = the day AFTER activity (e.g. sleep quality the night after exercising)"
    ),
):
    """Window: last `days` (default 30). Baseline: the rest-day mean. n:
    `active_day_count` / `rest_day_count`.

    Compares outcome_metric's mean on above-median-activity days
    ("active") vs at-or-below-median days ("rest"), e.g. "do I sleep
    better after exercising" -> outcome_metric=sleepScore, lag_days=1.
    "Active" is defined by a median split of activeKilocalories over the
    SAME window (not a fixed calorie number), since a fixed threshold
    wouldn't fit every fitness level. Today is left out of the split: its
    calorie count isn't final. Same test as /health-trend, with "inconclusive"
    when the days can't settle it; difference_ci95_low..high is the likely
    range of active minus rest. Requires at least
    ACTIVE_REST_MIN_DAYS_PER_GROUP distinct days in EACH group after
    applying the lag, or 422s."""
    activity_points = complete_days(
        "activeKilocalories", query_daily("activeKilocalories", MEASUREMENT_BY_METRIC["activeKilocalories"], days)
    )
    if not activity_points:
        raise HTTPException(status_code=404, detail=f"No activeKilocalories data found in the last {days} days.")

    activity_values = sorted(p.value for p in activity_points)
    median_kcal = statistics.median(activity_values)

    active_dates = {p.date for p in activity_points if p.value > median_kcal}
    rest_dates = {p.date for p in activity_points if p.value <= median_kcal}

    if lag_days > 0:
        active_dates = {(datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat() for d in active_dates}
        rest_dates = {(datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat() for d in rest_dates}

    outcome_measurement = MEASUREMENT_BY_METRIC[outcome_metric]
    # Query a slightly wider window than the activity data to make sure the
    # lag-shifted outcome dates (which can land after the activity window's
    # own end) are actually covered.
    outcome_points = complete_days(outcome_metric, query_daily(outcome_metric, outcome_measurement, days + lag_days))
    if not outcome_points:
        raise HTTPException(status_code=404, detail=f"No data found for {outcome_metric} in the last {days} days.")

    outcome_by_date = {p.date: p.value for p in outcome_points}
    active_values = {d: outcome_by_date[d] for d in active_dates if d in outcome_by_date}
    rest_values = {d: outcome_by_date[d] for d in rest_dates if d in outcome_by_date}

    if len(active_values) < ACTIVE_REST_MIN_DAYS_PER_GROUP or len(rest_values) < ACTIVE_REST_MIN_DAYS_PER_GROUP:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(active_values)} active-day and {len(rest_values)} rest-day point(s) with "
                f"matching {outcome_metric} data - need at least {ACTIVE_REST_MIN_DAYS_PER_GROUP} of each "
                "to compare reliably."
            ),
        )

    other_days = {d: v for d, v in outcome_by_date.items() if d not in active_values and d not in rest_values}
    comparison = compare_metric_days(outcome_metric, active_values, rest_values, other_days)
    direction: Literal[
        "higher_after_active_days", "higher_after_rest_days", "no_meaningful_difference", "inconclusive"
    ] = {
        "higher": "higher_after_active_days", "lower": "higher_after_rest_days", "same": "no_meaningful_difference"
    }.get(comparison.result.verdict(), "inconclusive")  # type: ignore[assignment]

    return ActiveRestComparisonResponse(
        outcome_metric=outcome_metric,
        days=days,
        lag_days=lag_days,
        active_day_threshold_kcal=round(median_kcal, 1),
        active_day_count=len(active_values),
        rest_day_count=len(rest_values),
        active_day_mean=round(statistics.fmean(active_values.values()), 2),
        rest_day_mean=round(statistics.fmean(rest_values.values()), 2),
        percent_difference=comparison.percent_difference,
        direction=direction,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
    )



# Lifestyle-journal effects: garmin-grafana stores the Garmin Connect
# lifestyle journal (alcohol, caffeine, fasting, custom behaviours) in
# LifestyleJournal, one point per behaviour per logged day, tagged with the
# behaviour's name, at UTC midnight of the logged date (hence its place in
# UTC_MIDNIGHT_MEASUREMENTS). status is 1 for "yes" and 0 otherwise; value
# is the summed amount (drinks, cups) when the behaviour has one. A day with
# no point was not logged at all, which is not the same as "no", so it is
# left out of both groups.
#
# Same statistical shape as /health-active-rest-comparison (two groups of
# days, outcome shifted by lag_days, judged against the "no" group), but run once per behaviour and per outcome, and a
# behaviour without enough days in either group is reported as such instead
# of failing the whole request.
LIFESTYLE_MIN_DAYS_PER_GROUP = ACTIVE_REST_MIN_DAYS_PER_GROUP
# Below this many days in either group a result is returned but marked
# low_confidence: four evenings is enough to compute a mean, not to trust it.
LIFESTYLE_CONFIDENT_DAYS_PER_GROUP = 10
LIFESTYLE_DEFAULT_OUTCOMES = ["sleepScore", "avgOvernightHrv", "restingHeartRate"]


class LifestyleOutcome(BaseModel):
    metric: str
    yes_day_count: int
    no_day_count: int
    yes_mean: Optional[float] = None
    no_mean: Optional[float] = None
    percent_difference: Optional[float] = None
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None
    direction: Literal[
        "higher_after_yes", "lower_after_yes", "no_meaningful_difference", "inconclusive", "not_enough_days"
    ] = "inconclusive"
    low_confidence: bool = False


class LifestyleBehaviorEffect(BaseModel):
    behavior: str
    yes_days: int
    no_days: int
    mean_amount_on_yes_days: Optional[float] = None
    analyzable: bool
    note: Optional[str] = None
    outcomes: list[LifestyleOutcome]


class LifestyleEffectsResponse(BaseModel):
    days: int
    lag_days: int
    min_days_per_group: int
    behaviors: list[LifestyleBehaviorEffect]


def _compare_groups(
    metric: str, yes: dict[str, float], no: dict[str, float], other_days: dict[str, float]
) -> tuple[LifestyleOutcome, Optional[stats.Comparison]]:
    """The outcome without its direction, which depends on every other
    comparison in the same request (see get_health_lifestyle_effects)."""
    if len(yes) < LIFESTYLE_MIN_DAYS_PER_GROUP or len(no) < LIFESTYLE_MIN_DAYS_PER_GROUP:
        return LifestyleOutcome(
            metric=metric, yes_day_count=len(yes), no_day_count=len(no), direction="not_enough_days"
        ), None
    comparison = compare_metric_days(metric, yes, no, other_days)
    return LifestyleOutcome(
        metric=metric,
        yes_day_count=len(yes),
        no_day_count=len(no),
        yes_mean=round(statistics.fmean(yes.values()), 2),
        no_mean=round(statistics.fmean(no.values()), 2),
        percent_difference=comparison.percent_difference,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
        direction="inconclusive",
        low_confidence=min(len(yes), len(no)) < LIFESTYLE_CONFIDENT_DAYS_PER_GROUP,
    ), comparison.result


def verdicts_together(results: list[stats.Comparison]) -> list[stats.Verdict]:
    """Verdicts for comparisons made in one request, corrected for their
    number: test 30 things and one or two would look real by luck."""
    adjusted = stats.adjust_p_values([result.p_value for result in results])
    return [result.verdict(p_value) for result, p_value in zip(results, adjusted)]


@app.get("/health-lifestyle-effects", response_model=LifestyleEffectsResponse)
def get_health_lifestyle_effects(
    days: int = Query(90, gt=0, le=730, description="How many days back to query"),
    lag_days: int = Query(
        1, ge=0, le=3, description="1 = the night/day AFTER the logged day (e.g. sleep after an evening drink), 0 = same day"
    ),
    outcome_metric: Optional[MetricName] = Query(
        None, description="One outcome to compare; default: sleepScore, avgOvernightHrv and restingHeartRate"
    ),
):
    """Window: last `days` (default 90). Baseline: the outcome's mean after
    days logged "no". n: `yes_day_count` / `no_day_count` per outcome.

    For each behaviour in the Garmin Connect lifestyle journal (alcohol,
    morning caffeine, fasting, ...), compares an outcome after days logged
    "yes" against days logged "no", e.g. "does alcohol lower my HRV the
    next night?". Unlogged days count in neither group. A difference counts
    as real only when it reaches the Smallest Worthwhile Change of the "no"
    days and stays significant after correcting for how many behaviours and
    outcomes were compared; otherwise it's "inconclusive", or
    "no_meaningful_difference" when a difference that big is ruled out.
    difference_ci95_low..high (yes minus no) isn't corrected, so it can
    exclude zero on an inconclusive result. Behaviours with fewer than LIFESTYLE_MIN_DAYS_PER_GROUP days in a
    group are listed with analyzable=false and a note, not a number. This is
    a correlation in your own data, not proof of cause."""
    since = timedelta(days=days)
    behaviors = sorted(db.distinct_tag_values(["LifestyleJournal"], "behavior", since=since))
    if not behaviors:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No lifestyle journal entries in the last {days} days. Log behaviours in Garmin Connect "
                "and keep 'lifestyle' in garmin-grafana's FETCH_SELECTION (it is there by default)."
            ),
        )

    outcome_metrics = [outcome_metric] if outcome_metric else LIFESTYLE_DEFAULT_OUTCOMES
    outcome_by_metric = {
        m: {p.date: p.value for p in complete_days(m, query_daily(m, MEASUREMENT_BY_METRIC[m], days + lag_days))}
        for m in outcome_metrics
    }

    def shift(day: str) -> str:
        return (datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat()

    results = []
    compared: list[tuple[LifestyleOutcome, stats.Comparison]] = []
    for behavior in behaviors:
        tags = {"behavior": behavior}
        status_by_day = dict(db.daily_mean("LifestyleJournal", "status", days, 0, "UTC", tags))
        if not status_by_day:
            # InfluxDB's tag listing can ignore the time filter, so a
            # behaviour last logged before the window still shows up here.
            continue
        yes = [d for d, v in status_by_day.items() if v >= 0.5]
        no = [d for d, v in status_by_day.items() if v < 0.5]
        amounts = dict(db.daily_mean("LifestyleJournal", "value", days, 0, "UTC", tags))
        yes_amounts = [amounts[d] for d in yes if amounts.get(d)]
        mean_amount = round(sum(yes_amounts) / len(yes_amounts), 2) if yes_amounts else None

        outcomes = []
        for m in outcome_metrics:
            by_date = outcome_by_metric[m]
            yes_values = {shift(d): by_date[shift(d)] for d in yes if shift(d) in by_date}
            no_values = {shift(d): by_date[shift(d)] for d in no if shift(d) in by_date}
            other_days = {d: v for d, v in by_date.items() if d not in yes_values and d not in no_values}
            outcome, comparison = _compare_groups(m, yes_values, no_values, other_days)
            outcomes.append(outcome)
            if comparison is not None:
                compared.append((outcome, comparison))

        analyzable = any(o.direction != "not_enough_days" for o in outcomes)
        note = None
        if not yes:
            note = f"Never logged 'yes' in the last {days} days, so there is nothing to compare."
        elif not no:
            note = f"Never logged 'no' in the last {days} days, so there is nothing to compare against."
        elif any(o.low_confidence for o in outcomes if o.direction != "not_enough_days"):
            note = (
                f"Based on only {len(yes)} 'yes' and {len(no)} 'no' day(s): treat as a hint until each group "
                f"has at least {LIFESTYLE_CONFIDENT_DAYS_PER_GROUP} days."
            )
        elif not analyzable:
            note = (
                f"Only {len(yes)} 'yes' and {len(no)} 'no' day(s) logged; each group needs at least "
                f"{LIFESTYLE_MIN_DAYS_PER_GROUP} days with outcome data. Keep logging to get a result."
            )
        results.append(
            LifestyleBehaviorEffect(
                behavior=behavior,
                yes_days=len(yes),
                no_days=len(no),
                mean_amount_on_yes_days=mean_amount,
                analyzable=analyzable,
                note=note,
                outcomes=outcomes,
            )
        )

    if not results:
        raise HTTPException(status_code=404, detail=f"No lifestyle journal entries in the last {days} days.")

    for (outcome, _), verdict in zip(compared, verdicts_together([c for _, c in compared])):
        outcome.direction = {
            "higher": "higher_after_yes", "lower": "lower_after_yes", "same": "no_meaningful_difference"
        }.get(verdict, "inconclusive")  # type: ignore[assignment]

    return LifestyleEffectsResponse(
        days=days, lag_days=lag_days, min_days_per_group=LIFESTYLE_MIN_DAYS_PER_GROUP, behaviors=results
    )

# Circadian rest-activity rhythm (nonparametric actigraphy analysis).
# Genuinely different from /health-sleep-regularity: that measures
# WHEN sleep starts/ends (a scalar time-of-day), this measures the SHAPE of
# the whole 24h activity pattern - two days with identical total steps can
# have very different fragmentation/consistency. Uses StepsIntraday
# directly (15-min resolution) rather than query_daily()'s daily GROUP BY time(1d),
# since this needs the intraday shape, not a daily total.
#
# Formulas verified against the actual R source (not just prose
# descriptions, which were ambiguous/inconsistent across sources) from
# tscnlab/LightLogR (github.com/tscnlab/LightLogR/blob/main/R/
# metric_interdaily_stability.R and metric_intradaily_variability.R),
# citing Van Someren et al. 1999 (Chronobiology International). Both IS
# and IV are computed on ONE pooled hourly-mean series across the whole
# multi-day window (not per-day-then-averaged) - this is IS/IV's actual
# defining structural difference. Population variance (divide by N, not
# N-1) is Van Someren's original convention, matching this file's other
# variance-based stats. RA (relative amplitude) is DIFFERENT - real-world
# literature confirms M10/L5 are computed PER CALENDAR DAY, then averaged
# across days (unlike IS/IV's single pooled series).
CIRCADIAN_RHYTHM_MIN_DAYS = 3


class CircadianRhythmResponse(BaseModel):
    days: int
    day_count: int
    interdaily_stability: float
    intradaily_variability: float
    relative_amplitude: Optional[float] = None
    interpretation: str


@app.get("/health-circadian-rhythm", response_model=CircadianRhythmResponse)
def get_health_circadian_rhythm(
    days: int = Query(14, gt=0, le=90, description="How many days back to query"),
):
    """Nonparametric circadian rest-activity rhythm analysis (Van Someren
    et al. 1999) from real 15-min StepsIntraday data - Interdaily Stability
    (IS, how similar the 24h activity pattern is day-to-day; 0=noise,
    1=perfectly stable), Intradaily Variability (IV, how fragmented
    activity is within a day; ~0=smooth sine-wave-like pattern, ~2=random
    noise), and Relative Amplitude (RA, (M10-L5)/(M10+L5) - the contrast
    between the 10 most-active and 5 least-active hours each day, averaged
    across days; higher = more robust day/night distinction). Requires at
    least CIRCADIAN_RHYTHM_MIN_DAYS full calendar days of StepsIntraday
    data, or 422s - IS specifically is undefined/meaningless with only one
    day of data (see Van Someren et al.)."""
    step_points = db.series("StepsIntraday", "StepsCount", since=timedelta(days=days))
    if not step_points:
        raise HTTPException(status_code=404, detail=f"No StepsIntraday data found in the last {days} days.")

    # Bucket raw 15-min points into hourly sums (steps accumulated that
    # hour), keyed by the full hour timestamp (for the pooled IS/IV series)
    # AND separately by (date, hour-of-day) for RA's per-day M10/L5.
    # Hours are summed in UTC, where none repeats or goes missing when the
    # clocks change, and then labelled with the local day and hour.
    local_tz = ZoneInfo(LOCAL_TZ)
    hourly_by_timestamp: dict[datetime, float] = {}
    for dt, steps in step_points:
        hour_bucket = dt.replace(minute=0, second=0, microsecond=0)
        hourly_by_timestamp[hour_bucket] = hourly_by_timestamp.get(hour_bucket, 0.0) + steps

    sorted_hours = sorted(hourly_by_timestamp.keys())
    hourly_values = [hourly_by_timestamp[h] for h in sorted_hours]
    n = len(hourly_values)

    day_count = len({h.astimezone(local_tz).date() for h in sorted_hours})
    if day_count < CIRCADIAN_RHYTHM_MIN_DAYS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {day_count} distinct day(s) of StepsIntraday data in the last {days} days - "
                f"need at least {CIRCADIAN_RHYTHM_MIN_DAYS} for meaningful circadian rhythm analysis."
            ),
        )

    grand_mean = sum(hourly_values) / n
    var_total = sum((v - grand_mean) ** 2 for v in hourly_values) / n

    # Interdaily Stability: average each hour-of-day (0-23) ACROSS all
    # days into one 24-value "average day," then take the variance of
    # THAT relative to the grand mean, divided by the total variance.
    by_hour_of_day: dict[int, list[float]] = {}
    for h, v in zip(sorted_hours, hourly_values):
        by_hour_of_day.setdefault(h.astimezone(local_tz).hour, []).append(v)
    avg_day = [sum(vals) / len(vals) for vals in by_hour_of_day.values()]
    p = len(avg_day)
    var_avg_day = sum((v - grand_mean) ** 2 for v in avg_day) / p
    interdaily_stability = round(var_avg_day / var_total, 4) if var_total > 0 else 0.0

    # Intradaily Variability: variance of consecutive hourly DIFFERENCES
    # (across the whole pooled series, ignoring day boundaries - a diff
    # spanning midnight into the next day is intentional, matching the
    # reference implementation exactly), divided by total variance.
    diffs = [hourly_values[i] - hourly_values[i - 1] for i in range(1, n)]
    var_diffs = sum(d ** 2 for d in diffs) / (n - 1)
    intradaily_variability = round(var_diffs / var_total, 4) if var_total > 0 else 0.0

    # Relative Amplitude: M10/L5 computed PER CALENDAR DAY (a 10-hour and
    # a 5-hour contiguous window, stepped hourly, over that day's 24
    # hourly values only), then averaged across days - confirmed this is
    # the real convention (distinct from IS/IV's single pooled series).
    by_date: dict = {}
    for h, v in zip(sorted_hours, hourly_values):
        local = h.astimezone(local_tz)
        by_date.setdefault(local.date(), {})[local.hour] = v

    daily_ra: list[float] = []
    for hours in by_date.values():
        if len(hours) < 24:
            continue  # partial day (first/last day in window) - skip for RA
        day_values = [hours[hh] for hh in range(24)]
        m10 = max(sum(day_values[i:i + 10]) / 10 for i in range(0, 24 - 10 + 1))
        l5 = min(sum(day_values[i:i + 5]) / 5 for i in range(0, 24 - 5 + 1))
        if (m10 + l5) > 0:
            daily_ra.append((m10 - l5) / (m10 + l5))

    relative_amplitude = round(sum(daily_ra) / len(daily_ra), 4) if daily_ra else None

    if interdaily_stability >= 0.6:
        stability_note = "a very consistent day-to-day activity pattern"
    elif interdaily_stability >= 0.4:
        stability_note = "a moderately consistent day-to-day activity pattern"
    else:
        stability_note = "a less consistent day-to-day activity pattern"
    interpretation = (
        f"{stability_note} (IS={interdaily_stability}), with "
        f"{'low' if intradaily_variability < 0.5 else 'moderate' if intradaily_variability < 1.0 else 'high'} "
        f"within-day fragmentation (IV={intradaily_variability})."
    )

    return CircadianRhythmResponse(
        days=days,
        day_count=day_count,
        interdaily_stability=interdaily_stability,
        intradaily_variability=intradaily_variability,
        relative_amplitude=relative_amplitude,
        interpretation=interpretation,
    )


# Body Battery drain/charge slope.
# Rather than a single daily max/min Body Battery scalar, tracks the RATE
# of overnight recharge and daytime drain separately - a self-referential
# "is my recovery keeping pace with my drain" signal, invisible to a daily
# min/max. Deliberately framed as tracking the wearer's own trend over
# time, not a claim about Body Battery's absolute accuracy - independent
# validation of Body Battery against ECG-based HRV found only moderate
# agreement, so absolute values here are treated as directional, same
# caveat this file already applies to other Garmin-derived scores.
#
# Reuses _detect_sleep_sessions (the same real SleepIntraday-based
# detection already verified for /health-sleep-regularity) to define
# exactly when "overnight" starts/ends each night, rather than inferring
# it from Body Battery's own min/max, since Body Battery's own peak/trough don't necessarily land exactly at
# sleep onset/wake (e.g. a person might still be dropping before actually
# falling asleep).
BODY_BATTERY_MIN_NIGHTS = 5


class BodyBatteryCycleResponse(BaseModel):
    days: int
    night_count: int
    mean_overnight_charge_rate: float  # Body Battery points gained per hour of sleep
    mean_daytime_drain_rate: float  # Body Battery points lost per hour awake
    charge_to_drain_ratio: float
    interpretation: str


@app.get("/health-body-battery-cycle", response_model=BodyBatteryCycleResponse)
def get_health_body_battery_cycle(
    days: int = Query(30, gt=0, le=90, description="How many days back to query"),
):
    """For each detected sleep session (see _detect_sleep_sessions), finds
    the closest real BodyBatteryIntraday reading to sleep onset and to
    wake time, then computes: overnight charge rate (points gained per
    hour between onset and wake) and daytime drain rate (points lost per
    hour between one night's wake and the NEXT night's onset). A
    charge_to_drain_ratio below 1.0 means recovery isn't keeping pace with
    daytime drain, on average, over the window - informational, not a
    clinical claim (Body Battery's own absolute accuracy has only moderate
    independent validation). Requires at least BODY_BATTERY_MIN_NIGHTS
    sessions with both a valid charge AND drain measurement, or 422s."""
    sessions = _detect_sleep_sessions(days)
    if not sessions:
        raise HTTPException(status_code=404, detail=f"No SleepIntraday stage data found in the last {days} days.")

    bb_points = db.series("BodyBatteryIntraday", "BodyBatteryLevel", since=timedelta(days=days + 1))
    if not bb_points:
        raise HTTPException(status_code=404, detail=f"No BodyBatteryIntraday data found in the last {days} days.")

    def _closest_value(target: datetime) -> Optional[float]:
        # BodyBatteryIntraday samples every ~3 min - a real match should
        # always be within a few minutes; a large gap (>30 min) means no
        # trustworthy reading exists near this timestamp.
        best = min(bb_points, key=lambda p: abs((p[0] - target).total_seconds()), default=None)
        if best is None or abs((best[0] - target).total_seconds()) > 1800:
            return None
        return best[1]

    charge_rates: list[float] = []
    drain_rates: list[float] = []
    for i, (onset, wake) in enumerate(sessions):
        value_at_onset = _closest_value(onset)
        value_at_wake = _closest_value(wake)
        sleep_hours = (wake - onset).total_seconds() / 3600
        if value_at_onset is not None and value_at_wake is not None and sleep_hours > 0:
            charge_rates.append((value_at_wake - value_at_onset) / sleep_hours)

        if i + 1 < len(sessions):
            next_onset = sessions[i + 1][0]
            awake_hours = (next_onset - wake).total_seconds() / 3600
            value_at_next_onset = _closest_value(next_onset)
            if value_at_wake is not None and value_at_next_onset is not None and awake_hours > 0:
                drain_rates.append((value_at_wake - value_at_next_onset) / awake_hours)

    if len(charge_rates) < BODY_BATTERY_MIN_NIGHTS or len(drain_rates) < BODY_BATTERY_MIN_NIGHTS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(charge_rates)} night(s) with a valid charge rate and {len(drain_rates)} with a "
                f"valid drain rate - need at least {BODY_BATTERY_MIN_NIGHTS} of each to compare reliably."
            ),
        )

    mean_charge = sum(charge_rates) / len(charge_rates)
    mean_drain = sum(drain_rates) / len(drain_rates)
    ratio = round(mean_charge / abs(mean_drain), 3) if mean_drain != 0 else 0.0

    if ratio >= 1.1:
        interpretation = "Overnight recovery is outpacing daytime drain, on average, over this window."
    elif ratio >= 0.9:
        interpretation = "Overnight recovery is roughly keeping pace with daytime drain, on average, over this window."
    else:
        interpretation = (
            "Overnight recovery is not fully keeping pace with daytime drain, on average, over this window - "
            "worth noting if it persists, though this isn't a clinical measurement."
        )

    return BodyBatteryCycleResponse(
        days=days,
        night_count=len(charge_rates),
        mean_overnight_charge_rate=round(mean_charge, 2),
        mean_daytime_drain_rate=round(mean_drain, 2),
        charge_to_drain_ratio=ratio,
        interpretation=interpretation,
    )


# Heart Rate Recovery (HRR). garmin-fetch-data parses recorded-activity FIT
# files into the ActivityGPS measurement at whatever resolution the
# watch recorded (typically 1-second HR). HR recovery after peak exertion
# is a widely used fitness marker in exercise science (e.g. Cole et al.
# 1999, NEJM). This reports the measured drop as a fitness trend for the
# wearer to compare against their own history - it is not a clinical
# exercise test and makes no risk assessment.
#
# HONEST LIMITATION, not hidden: the standard protocol measures recovery
# exactly 60s after exercise STOPS. In everyday recordings peak HR often
# happens near the END of the recording, so there's often only a SHORT
# post-peak tail captured before the activity recording ends - not always
# a full 60 seconds. Rather than requiring a fixed 60s window (which would
# return nothing for many real activities) or
# silently claiming 60s when less was actually captured, this reports
# whatever recovery window the recording actually has, with the REAL
# elapsed seconds stated explicitly. Recording an extra 60-90s of standing
# rest before stopping a future activity (a behavior change, not a
# software fix) is what would give this a full 60s window going forward.
# Recovery is the drop at 60s after the peak, so a long cooldown (or a second
# effort) after the peak doesn't inflate it. A reading within the tolerance
# counts as the 60s one, because watches can record every few seconds.
HRR_TARGET_SECONDS = 60
HRR_TARGET_TOLERANCE_SECONDS = 5
HRR_MIN_RECOVERY_SECONDS = 20  # too short a captured window isn't a meaningful recovery measurement at all


class HeartRateRecoveryResponse(BaseModel):
    activity_id: str
    activity_date: str
    peak_hr: float
    recovery_hr: float
    hr_drop: float
    seconds_of_recovery_captured: float
    is_full_60s_window: bool
    interpretation: str


@app.get("/health-heart-rate-recovery", response_model=HeartRateRecoveryResponse)
def get_health_heart_rate_recovery(
    activity_id: Optional[str] = Query(
        None, description="Specific ActivityID to analyze - defaults to the most recent recorded activity with HR data"
    ),
):
    """Computes heart rate recovery: the drop from peak HR to the reading 60s
    later, or to the last one captured if the recording ends sooner, using real per-second HeartRate
    data from the ActivityGPS measurement (populated by
    garmin-fetch-data's FIT file parsing for recorded activities). See the
    module comment above for why this reports the ACTUAL recovery window
    captured (which may be less than 60s) rather than assuming a fixed
    window. The recording doesn't say when exercise stopped, so a peak in the
    middle of a session understates recovery. 404s if no ActivityGPS data exists at all, or for the
    requested activity_id specifically."""
    if activity_id:
        if not db.tag_value_exists("ActivityGPS", "ActivityID", activity_id):
            raise HTTPException(status_code=404, detail=f"No ActivityGPS data found for activity_id={activity_id}.")
        target_id = activity_id
    else:
        # The activity whose last heart-rate point is the most recent.
        target_id = db.latest_tag_value("ActivityGPS", "HeartRate", "ActivityID")
        if target_id is None:
            raise HTTPException(status_code=404, detail="No ActivityGPS data found.")

    points = db.series("ActivityGPS", "HeartRate", tag=("ActivityID", target_id))
    if not points:
        raise HTTPException(status_code=404, detail=f"No HeartRate data found for activity_id={target_id}.")

    peak_hr = max(v for _, v in points)
    # The last reading at the peak: recovery starts when HR leaves it.
    peak_time = max(t for t, v in points if v == peak_hr)
    tail = [
        (seconds, v)
        for seconds, v in (((t - peak_time).total_seconds(), v) for t, v in points)
        if 0 <= seconds <= HRR_TARGET_SECONDS + HRR_TARGET_TOLERANCE_SECONDS
    ]
    seconds_captured, recovery_hr = min(tail, key=lambda p: abs(p[0] - HRR_TARGET_SECONDS))

    if seconds_captured < HRR_MIN_RECOVERY_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {seconds_captured:.0f}s of recovery captured after peak HR for activity_id={target_id} - "
                f"need at least {HRR_MIN_RECOVERY_SECONDS}s for a meaningful measurement. Leaving the activity "
                "recording for an extra 60-90s of standing rest before stopping would capture a real recovery window."
            ),
        )

    hr_drop = round(peak_hr - recovery_hr, 1)
    is_full_60s = seconds_captured >= HRR_TARGET_SECONDS - HRR_TARGET_TOLERANCE_SECONDS

    if is_full_60s:
        note = f"measured {seconds_captured:.0f}s after the peak; if you kept exercising after it, this understates recovery"
    else:
        note = (
            f"only {seconds_captured:.0f}s of recovery was captured after the peak - "
            "this is a partial window, not the standard 60-second measurement"
        )
    interpretation = f"Heart rate dropped {hr_drop:.0f} bpm from peak ({peak_hr:.0f}) - {note}."

    return HeartRateRecoveryResponse(
        activity_id=target_id,
        activity_date=peak_time.astimezone(ZoneInfo(LOCAL_TZ)).date().isoformat(),
        peak_hr=peak_hr,
        recovery_hr=recovery_hr,
        hr_drop=hr_drop,
        seconds_of_recovery_captured=round(seconds_captured, 0),
        is_full_60s_window=is_full_60s,
        interpretation=interpretation,
    )


@app.get("/health-metric", response_model=HealthMetricResponse)
def get_health_metric(
    metric: MetricName = Query(..., description="Metric field name to query"),
    days: int = Query(..., gt=0, le=730, description="How many days back to query"),
    long_window_days: Optional[int] = Query(
        None,
        gt=0,
        le=730,
        description=(
            "Optional. If set (and greater than `days`), also computes the mean over this "
            "longer window as a more stable baseline - a short window's own mean can shift "
            "meaningfully just from sampling variance, so comparing against a longer-window "
            "mean distinguishes a real recent shift from short-window noise."
        ),
    ),
):
    """Window: last `days` (required), optionally also `long_window_days`.
    Baseline: none (descriptive). n: `point_count` (`long_window_point_count`).

    Query a health metric over a date range. Returns real min/max/mean/latest
    values with dates from the database - not a paraphrase of a document. Also
    flags staleness (data older than expected) and sparsity (fewer points
    than expected for this measurement's normal cadence) so a stale/thin
    result isn't reported with false confidence."""
    return build_health_metric_response(metric, days, long_window_days)


# One representative metric per health area (vitals, sleep, recovery,
# fitness) - gives a single-call snapshot instead of requiring 5+ separate
# tool calls, which also reduces the chance of a small local LLM skipping a
# tool call it needed.
SUMMARY_METRICS = [
    *(getattr(EXTENSION, "EXTRA_SUMMARY_METRICS", []) if EXTENSION is not None else []),
    "restingHeartRate",
    "sleepTimeSeconds",
    "sleepScore",
    "avgOvernightHrv",
    "restStressPercentage",
    "VO2_max_value",
]


class HealthSummaryResponse(BaseModel):
    days: int
    generated_at: str
    metrics: dict[str, HealthMetricResponse]
    errors: dict[str, str]


@app.get("/health-summary", response_model=HealthSummaryResponse)
def get_health_summary(
    days: int = Query(7, gt=0, le=730, description="How many days back to query for each metric"),
):
    """Window: last `days` (default 7) for every metric. Baseline: none
    (descriptive). n: each metric's `point_count` inside `metrics`.

    One call returning a snapshot of key wellness metrics (resting HR,
    sleep duration/score, HRV, stress, VO2 max) instead of requiring a separate tool call per metric. A single
    metric failing (e.g. no data in range) is recorded in `errors` and
    excluded from `metrics`, rather than failing the whole request."""
    metrics: dict[str, HealthMetricResponse] = {}
    errors: dict[str, str] = {}

    for metric in SUMMARY_METRICS:
        try:
            metrics[metric] = build_health_metric_response(metric, days)
        except HTTPException as e:
            errors[metric] = e.detail
        except Exception as e:  # noqa: BLE001 - one bad metric must not break the whole summary
            errors[metric] = str(e)

    return HealthSummaryResponse(
        days=days,
        generated_at=datetime.now(timezone.utc).isoformat(),
        metrics=metrics,
        errors=errors,
    )


class AnnotationRequest(BaseModel):
    text: str
    date: Optional[str] = None  # YYYY-MM-DD; defaults to now
    # Last day (YYYY-MM-DD, inclusive) of a note that covers a period, such
    # as a holiday or a course of medication. Needs `date`.
    end_date: Optional[str] = None


class AnnotationResponse(BaseModel):
    success: bool
    text: str
    timestamp: str
    end_date: Optional[str] = None


class AnnotationsListResponse(BaseModel):
    days: int
    annotations: list[dict]


@app.post("/annotation", response_model=AnnotationResponse)
def create_annotation(req: AnnotationRequest):
    """Log an intervention/context annotation ("started medication X",
    "travel week", "changed sleep schedule") into the database's
    HealthAnnotations measurement (a table, on PostgreSQL). Without these
    markers, n-of-1 trend data can't separate an intervention effect from
    drift. Written to the database (not a local file) so Grafana can draw them as vertical annotation
    lines across every chart (add an annotation query on HealthAnnotations)."""
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Annotation text must not be empty.")
    if len(text) > 500:
        raise HTTPException(status_code=422, detail="Annotation text too long (max 500 chars).")

    if req.end_date is not None:
        if req.date is None:
            raise HTTPException(status_code=422, detail="end_date needs a start date: give date as well.")
        try:
            start_day = datetime.strptime(req.date, "%Y-%m-%d").date()
            end_day = datetime.strptime(req.end_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date or end_date - expected YYYY-MM-DD.")
        if end_day < start_day:
            raise HTTPException(status_code=422, detail="end_date is before date.")

    if req.date is not None:
        try:
            # Anchor a date-only annotation at noon local time so it lands
            # unambiguously on that calendar day regardless of tz bucketing.
            local_noon = datetime.strptime(req.date, "%Y-%m-%d").replace(hour=12, tzinfo=ZoneInfo(LOCAL_TZ))
            ts = local_noon.astimezone(timezone.utc)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid date '{req.date}' - expected YYYY-MM-DD.")
    else:
        ts = datetime.now(timezone.utc)

    ts_ns = int(ts.timestamp() * 1_000_000_000)
    if req.date is not None:
        # InfluxDB keeps one point per (measurement, tags, timestamp): every
        # date-only annotation for a day lands on the same noon timestamp, so
        # a second one would silently overwrite the first. A sub-second
        # offset keeps them distinct and still on that day.
        ts_ns += time.time_ns() % 1_000_000_000
    db.write_annotation(ts_ns, text, req.end_date)

    return AnnotationResponse(success=True, text=text, timestamp=ts.isoformat(), end_date=req.end_date)


@app.get("/annotations", response_model=AnnotationsListResponse)
def list_annotations(
    days: int = Query(30, gt=0, le=730, description="How many days back to list annotations"),
):
    """List intervention/context annotations logged in the last N days. A
    note that covers a period has end_date, its last day (inclusive); pass
    date and end_date to /health-period-comparison to see what changed."""
    annotations = [
        {"timestamp": time_str, "date": local_date(time_str), "text": text, "end_date": end_date}
        for time_str, text, end_date in db.list_annotations(timedelta(days=days))
    ]

    return AnnotationsListResponse(days=days, annotations=annotations)


# Period comparison: "did the holiday / the new medication / the training
# block change anything?" Compares each metric during a period (usually one
# from a note with an end_date) against the days just before it, with the same
# test as /health-trend.
PERIOD_DEFAULT_METRICS = ["sleepScore", "avgOvernightHrv", "restingHeartRate", "totalSteps"]
PERIOD_MIN_DAYS = 4  # per side, to compute a mean and an SD at all
PERIOD_CONFIDENT_DAYS = 10  # below this on either side, low_confidence


class PeriodMetricComparison(BaseModel):
    metric: str
    period_day_count: int
    baseline_day_count: int
    period_mean: Optional[float] = None
    baseline_mean: Optional[float] = None
    percent_difference: Optional[float] = None
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None
    direction: Literal[
        "higher_during_period", "lower_during_period", "no_meaningful_difference", "inconclusive", "not_enough_days"
    ] = "inconclusive"
    low_confidence: bool = False


class PeriodComparisonResponse(BaseModel):
    start_date: str
    end_date: str
    is_ongoing: bool
    days_elapsed: int
    baseline_start: str
    baseline_end: str
    min_days: int
    metrics: list[PeriodMetricComparison]
    annotations: list[dict]
    note: Optional[str] = None


def _compare_period(
    metric: str, period: dict[str, float], baseline: dict[str, float]
) -> tuple[PeriodMetricComparison, Optional[stats.Comparison]]:
    """As _compare_groups: the direction is filled in once all are known."""
    counts = {"metric": metric, "period_day_count": len(period), "baseline_day_count": len(baseline)}
    if len(period) < PERIOD_MIN_DAYS or len(baseline) < PERIOD_MIN_DAYS:
        return PeriodMetricComparison(**counts, direction="not_enough_days"), None
    comparison = compare_metric_days(metric, period, baseline)
    return PeriodMetricComparison(
        **counts,
        period_mean=round(statistics.fmean(period.values()), 2),
        baseline_mean=round(statistics.fmean(baseline.values()), 2),
        percent_difference=comparison.percent_difference,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
        direction="inconclusive",
        low_confidence=min(len(period), len(baseline)) < PERIOD_CONFIDENT_DAYS,
    ), comparison.result


@app.get("/health-period-comparison", response_model=PeriodComparisonResponse)
def get_health_period_comparison(
    start_date: str = Query(..., description="First day of the period, YYYY-MM-DD (a note's date)"),
    end_date: Optional[str] = Query(
        None, description="Last day of the period, inclusive (a note's end_date); default and cap: today"
    ),
    baseline_days: int = Query(28, ge=7, le=180, description="Days just before start_date to compare against"),
    metric: Optional[MetricName] = Query(
        None, description="One metric; default: sleepScore, avgOvernightHrv, restingHeartRate, totalSteps"
    ),
):
    """Window: start_date..end_date (default today). Baseline: the
    `baseline_days` (default 28) days just before start_date. n:
    `period_day_count` / `baseline_day_count` per metric.

    Did something change during a period, such as a holiday, a new
    medication or a training block? Take the dates from /annotations (a
    note's date and end_date). A difference counts as real only when it
    reaches the Smallest Worthwhile Change of the baseline days and stays
    significant after correcting for the number of metrics; "inconclusive"
    means the days can't settle it. difference_ci95_low..high (period minus
    baseline) isn't corrected. A period
    still under way (end_date today or later) is compared on the days so
    far and marked is_ongoing; today's step count is left out because the
    day isn't over. Each side needs PERIOD_MIN_DAYS days; results are
    low_confidence below PERIOD_CONFIDENT_DAYS. A difference in your own
    data, not proof of what caused it."""
    today = datetime.now(ZoneInfo(LOCAL_TZ)).date()
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else today
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid start_date or end_date - expected YYYY-MM-DD.")
    if end < start:
        raise HTTPException(status_code=422, detail="end_date is before start_date.")
    if start > today:
        raise HTTPException(status_code=422, detail="start_date is in the future; there is nothing to compare yet.")
    is_ongoing = end >= today
    end = min(end, today)
    baseline_start = start - timedelta(days=baseline_days)
    baseline_end = start - timedelta(days=1)
    span_days = (today - baseline_start).days + 1
    if span_days > 730:
        raise HTTPException(status_code=422, detail="The baseline starts more than 730 days ago.")

    results = []
    compared: list[tuple[PeriodMetricComparison, stats.Comparison]] = []
    for m in [metric] if metric else PERIOD_DEFAULT_METRICS:
        last_day = end - timedelta(days=1) if (m in PARTIAL_TODAY_METRICS and end == today) else end
        by_date = {p.date: p.value for p in query_daily(m, MEASUREMENT_BY_METRIC[m], span_days)}
        period = {d: v for d, v in by_date.items() if start.isoformat() <= d <= last_day.isoformat()}
        baseline = {d: v for d, v in by_date.items() if baseline_start.isoformat() <= d <= baseline_end.isoformat()}
        result, comparison = _compare_period(m, period, baseline)
        results.append(result)
        if comparison is not None:
            compared.append((result, comparison))
    for (result, _), verdict in zip(compared, verdicts_together([c for _, c in compared])):
        result.direction = {
            "higher": "higher_during_period", "lower": "lower_during_period", "same": "no_meaningful_difference"
        }.get(verdict, "inconclusive")  # type: ignore[assignment]

    notes = [
        {"date": day, "text": text, "end_date": note_end}
        for day, text, note_end in (
            (local_date(t), text, note_end) for t, text, note_end in db.list_annotations(timedelta(days=span_days))
        )
        if day <= end.isoformat() and (note_end or day) >= baseline_start.isoformat()
    ]
    note = None
    if all(r.direction == "not_enough_days" for r in results):
        note = (
            f"Each side needs at least {PERIOD_MIN_DAYS} days with data. "
            + ("The period is still under way; check again in a few days." if is_ongoing else "")
        ).strip()
    elif any(r.low_confidence for r in results if r.direction != "not_enough_days"):
        note = (
            f"Fewer than {PERIOD_CONFIDENT_DAYS} days on one side for some metrics: treat those as a hint, "
            "not a finding."
        )

    return PeriodComparisonResponse(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        is_ongoing=is_ongoing,
        days_elapsed=(end - start).days + 1,
        baseline_start=baseline_start.isoformat(),
        baseline_end=baseline_end.isoformat(),
        min_days=PERIOD_MIN_DAYS,
        metrics=results,
        annotations=notes,
        note=note,
    )


# Broader metric set than SUMMARY_METRICS: the data summary is meant to be
# a comprehensive record you can bring to an appointment or share with a
# coach, so it uses the fuller set rather than the short snapshot list.
DATA_SUMMARY_METRICS = [
    ("restingHeartRate", "Resting Heart Rate", "bpm"),
    ("maxHeartRate", "Max Heart Rate", "bpm"),
    ("minHeartRate", "Min Heart Rate", "bpm"),
    ("sleepTimeSeconds", "Sleep Duration", "sec"),
    ("sleepScore", "Sleep Score", ""),
    ("avgOvernightHrv", "Overnight HRV", "ms"),
    ("restStressPercentage", "Rest Stress", "%"),
    ("bodyBatteryAtWakeTime", "Body Battery at Wake", ""),
    ("bodyBatteryLowestValue", "Body Battery Daily Low", ""),
    ("VO2_max_value", "VO2 Max", "mL/kg/min"),
    ("totalSteps", "Steps", ""),
    ("averageRespirationValue", "Overnight Respiration", "brpm"),
    ("averageSpO2Value", "Overnight SpO2", "%"),
]

# The methodology appendix is a condensed pointer, not a full copy of
# docs/ANALYTICS.md, so a reader on paper still gets the key caveats about
# consumer-wearable data; docs/ANALYTICS.md holds the full detail.
DATA_SUMMARY_METHODOLOGY = """## Methodology & Data Quality Notes

- **Wrist-derived HRV, SpO2, stress, and sleep staging are consumer-grade
  estimates** (Garmin optical/PPG sensing), not medical-grade measurements.
  Useful for trends; not comparable to ECG-derived clinical values.
- **Trend classification** compares the period with the equal period before
  it. "Increasing" or "decreasing" needs a difference of at least half the
  earlier period's standard deviation and a 95% confidence interval that
  excludes no change; "stable" means a difference that size was ruled out;
  "inconclusive" means the days were too few or too variable to tell.
- **Outlier detection** uses a modified z-score (median + MAD, Iglewicz &
  Hoaglin 1993); a flagged point is unusual relative to this person's own
  recent data, not a population norm.
- This is a summary of consumer-wearable data, not a medical record or
  clinical assessment. Full methodology and citations are in the project's
  docs/ANALYTICS.md.
"""


def _daily_table_markdown(days: int, metrics: Optional[list] = None) -> str:
    """One row per calendar day, one column per DATA_SUMMARY_METRICS entry
    (or per entry of `metrics`)
    - the "raw daily tables" part of the export, distinct from the
    aggregated trend/outlier summary below it. Built from independent
    per-metric database queries (same as build_health_metric_response),
    then pivoted date-major so a reader can scan a single day's row
    across all metrics rather than one metric's column across all days."""
    metrics = metrics or DATA_SUMMARY_METRICS
    by_date: dict[str, dict[str, float]] = {}
    for metric, _, _ in metrics:
        measurement = MEASUREMENT_BY_METRIC[metric]
        for point in query_daily(metric, measurement, days):
            by_date.setdefault(point.date, {})[metric] = point.value

    if not by_date:
        return "*No data available in this window.*\n"

    header = "| Date | " + " | ".join(label for _, label, _ in metrics) + " |\n"
    header += "|---|" + "---|" * len(metrics) + "\n"
    rows = []
    for date in sorted(by_date.keys()):
        row_values = []
        for metric, _, unit in metrics:
            v = by_date[date].get(metric)
            row_values.append(f"{v:g}{unit}" if v is not None else "-")
        rows.append(f"| {date} | " + " | ".join(row_values) + " |")

    return header + "\n".join(rows) + "\n"


def _analytics_summary_markdown(days: int, metrics: Optional[list] = None) -> str:
    """The 'analytics summary' part of the export - trend classification
    and any outliers per metric over the same window as the raw table
    above, reusing the exact same in-process function calls /health-summary
    already uses for build_health_metric_response, plus direct calls to the
    get_health_trend/get_health_outliers route handlers (plain functions,
    no FastAPI request-scoped dependencies, so calling them directly here
    is safe - same pattern /health-summary already established for
    build_health_metric_response)."""
    lines = []
    for metric, label, unit in metrics or DATA_SUMMARY_METRICS:
        try:
            trend = get_health_trend(metric=metric, period_days=min(days, 90))
        except HTTPException:
            # Plain text, no markdown emphasis markers - metric field names
            # like VO2_max_value contain underscores
            # that collide with markdown's _italic_ syntax when wrapped in
            # them (e.g. "_...VO2_max_value..._" renders as "VO2maxvalue"
            # with the underscores silently eaten as emphasis markers,
            # confirmed by inspecting the actual rendered PDF output).
            lines.append(f"- **{label}:** not enough prior-period data yet to compute a trend.")
            continue

        unit_str = f" {unit}" if unit else ""
        line = (
            f"- **{label}:** {trend.current_mean:g}{unit_str} — {trend.direction} "
            f"({trend.percent_change:+.1f}% vs prior period)"
        )
        try:
            outliers = get_health_outliers(metric=metric, days=days)
            if outliers.outliers:
                dates = ", ".join(o.date for o in outliers.outliers)
                line += f" — {len(outliers.outliers)} outlier day(s): {dates}"
        except HTTPException:
            pass
        lines.append(line)

    return "\n".join(lines) + "\n"


def _resolve_data_summary_days(days: int, start: Optional[str]) -> int:
    """Shared by /health-data-summary and /health-data-summary-pdf so the
    `start` YYYY-MM-DD override logic (and its error message) exists in
    exactly one place."""
    if not start:
        return days
    try:
        start_date = datetime.strptime(start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail=f"start must be YYYY-MM-DD, got '{start}'")
    return max((datetime.now(ZoneInfo(LOCAL_TZ)).date() - start_date).days, 1)


DATA_SUMMARY_HEADING = (
    "# Health Data Summary\n\n"
    "_Consumer wearable data from Garmin, summarised against the wearer's own history. Not a medical record._\n\n"
)


def _build_data_summary_markdown(
    days: int,
    metrics: Optional[list] = None,
    methodology: Optional[str] = None,
    heading: Optional[str] = None,
) -> str:
    """Shared by /health-data-summary (returns this directly) and
    /health-data-summary-pdf (converts this to PDF via Gotenberg) - one
    code path building the document, not two. An extension can pass its
    own metric list, methodology notes and heading."""
    end_date = datetime.now(timezone.utc).astimezone(ZoneInfo(LOCAL_TZ)).strftime("%Y-%m-%d")
    start_date_label = (datetime.now(timezone.utc) - timedelta(days=days)).astimezone(ZoneInfo(LOCAL_TZ)).strftime("%Y-%m-%d")

    md = (heading or DATA_SUMMARY_HEADING) + f"**Period:** {start_date_label} to {end_date} ({days} days)\n\n"
    md += "## Raw Daily Values\n\n"
    md += _daily_table_markdown(days, metrics)
    md += "\n## Analytics Summary\n\n"
    md += _analytics_summary_markdown(days, metrics)
    md += "\n" + (methodology or DATA_SUMMARY_METHODOLOGY)
    return md


DATA_SUMMARY_DAYS_DESCRIPTION = "How many days back from today to include"
DATA_SUMMARY_START_DESCRIPTION = (
    "Optional YYYY-MM-DD. If given, overrides `days` by computing days-back-from-today "
    "from this date - the window always ends today, it cannot end in the past, since "
    "every analytics function in this codebase is 'days back from now', not an "
    "arbitrary historical range."
)


@app.get("/health-data-summary", response_class=PlainTextResponse)
def get_health_data_summary(
    days: int = Query(90, gt=0, le=730, description=DATA_SUMMARY_DAYS_DESCRIPTION),
    start: Optional[str] = Query(None, description=DATA_SUMMARY_START_DESCRIPTION),
):
    """Generates a single markdown data summary (for your own records, a
    coach, or to bring to an appointment):
    a raw daily table (one row per day, one column per tracked metric),
    an analytics summary (trend direction + outliers per metric, reusing
    the exact same computation every other endpoint uses), and a condensed
    methodology/data-quality appendix. Returns plain markdown text (not
    JSON) so it can be piped straight to a file or to /health-data-summary-pdf.
    days is capped at 730 (2 years) matching every other endpoint's window limit."""
    days = _resolve_data_summary_days(days, start)
    return _build_data_summary_markdown(days)


# Optional: a Gotenberg (https://gotenberg.dev) instance for PDF rendering.
# Leave unset to disable /health-data-summary-pdf (the markdown endpoint
# works without it).
GOTENBERG_URL = os.environ.get("GOTENBERG_URL", "")

# Minimal print-friendly wrapper - Gotenberg's Chromium markdown route
# requires a full HTML document containing this exact Go-template
# placeholder, not raw markdown alone. Table borders/padding matter because
# the daily table is a real multi-column pipe-table that needs to stay
# readable on a printed page.
DATA_SUMMARY_PDF_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8"><style>
  /* Landscape, not portrait - the raw daily table has ~20 columns (one
     per tracked metric), which doesn't fit a portrait page width at any
     readable font size. Confirmed by inspecting the actual rendered PDF:
     portrait clipped the rightmost 2-3 columns off the page entirely. */
  @page { margin: 1cm; size: A4 landscape; }
  body { font-family: sans-serif; font-size: 9pt; }
  table { border-collapse: collapse; width: 100%; font-size: 6.5pt; table-layout: fixed; }
  th, td { border: 1px solid #ccc; padding: 2px 3px; text-align: left; overflow-wrap: break-word; }
  th:first-child, td:first-child { white-space: nowrap; }
  h1 { font-size: 15pt; } h2 { font-size: 12pt; }
</style></head>
<body>{{ toHTML "export.md" }}</body></html>
"""


@app.get("/health-data-summary-pdf")
def get_health_data_summary_pdf(
    days: int = Query(90, gt=0, le=730, description=DATA_SUMMARY_DAYS_DESCRIPTION),
    start: Optional[str] = Query(None, description=DATA_SUMMARY_START_DESCRIPTION),
):
    """Same document as /health-data-summary, converted to a PDF via a
    Gotenberg service (set GOTENBERG_URL). Wraps the markdown in a minimal
    print-friendly HTML template and posts both files to Gotenberg's
    Chromium markdown route in one call. 503s if GOTENBERG_URL isn't set."""
    if not GOTENBERG_URL:
        raise HTTPException(status_code=503, detail="PDF export is disabled - set GOTENBERG_URL to enable it.")
    days = _resolve_data_summary_days(days, start)
    md = _build_data_summary_markdown(days)

    try:
        resp = requests.post(
            f"{GOTENBERG_URL}/forms/chromium/convert/markdown",
            files=[
                ("files", ("index.html", DATA_SUMMARY_PDF_TEMPLATE, "text/html")),
                ("files", ("export.md", md, "text/markdown")),
            ],
            timeout=30,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Gotenberg PDF conversion failed: {e}")

    end_date = datetime.now(timezone.utc).astimezone(ZoneInfo(LOCAL_TZ)).strftime("%Y-%m-%d")
    filename = f"health-data-summary-{end_date}.pdf"
    return Response(
        content=resp.content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class ActiveRecentlyResponse(BaseModel):
    was_active_recently: bool
    lookback_minutes: int
    overlapping_activity_id: Optional[str] = None
    activity_start: Optional[str] = None
    activity_end: Optional[str] = None


@app.get("/health-was-active-recently", response_model=ActiveRecentlyResponse)
def get_health_was_active_recently(
    minutes_back: int = Query(
        50,
        gt=0,
        le=240,
        description=(
            "How many minutes back to check for an overlapping recorded activity. Default 50 "
            "covers both 'currently mid-workout' and 'finished shortly before now'."
        ),
    ),
):
    """Checks whether any recorded activity (from ActivityGPS, populated by
    garmin-fetch-data's FIT-file parsing) overlaps the last `minutes_back`
    minutes - real ground truth from the watch's own activity recording,
    not an inferred proxy (like a phone's coarse activity-recognition
    sensor or an arbitrary heart-rate threshold). Useful for home-automation
    rules (for example, a high-stress reminder) that should stay quiet
    during or just after exercise: Garmin's live 'stress' score is HRV-derived
    and legitimately spikes during real physical exertion the same way it
    would for mental stress - Garmin's own daily summary already splits
    'activity stress' from 'rest stress' for exactly this reason, but the
    live stress sensor doesn't make that distinction."""
    # Step 1: does any ActivityID have a point inside the lookback window?
    activity_id = db.first_tag_value_since(
        "ActivityGPS", "HeartRate", "ActivityID", timedelta(minutes=minutes_back)
    )
    if activity_id is None:
        return ActiveRecentlyResponse(was_active_recently=False, lookback_minutes=minutes_back)

    # Step 2: the real first/last point timestamps of that activity's
    # ENTIRE recording, not just the portion inside the lookback window.
    first = db.series("ActivityGPS", "HeartRate", tag=("ActivityID", activity_id), limit=1)
    last = db.series("ActivityGPS", "HeartRate", tag=("ActivityID", activity_id), descending=True, limit=1)
    activity_start = db.format_time(first[0][0]) if first else None
    activity_end = db.format_time(last[0][0]) if last else None

    return ActiveRecentlyResponse(
        was_active_recently=True,
        lookback_minutes=minutes_back,
        overlapping_activity_id=activity_id,
        activity_start=activity_start,
        activity_end=activity_end,
    )


@app.get("/health-metrics/available")
def list_available_metrics():
    """List all queryable metric names and which measurement/source they come from."""
    return {
        "metrics": [
            {"name": name, "measurement": measurement}
            for name, measurement in MEASUREMENT_BY_METRIC.items()
        ]
    }


# ---------------------------------------------------------------------------
# Chest-strap HRV (needs rr_extractor.py) and blood-pressure logging
# ---------------------------------------------------------------------------

# Morning chest-strap HRV. Wrist HRV is fine for
# trends against a personal baseline but not as an absolute number: vs ECG,
# a Garmin Forerunner 955's single HRV readings were off by -43% to +118%
# (reading lower as true HRV rises) while resting HR agreed within ~0.5 bpm
# (Sensors, Oct 2026), and the error direction differs between people
# (Sinichi et al., 2026 preprint); other watch models weren't tested. A
# short seated HRM-200 recording each morning gives ECG
# beat timing instead. Standard practice (Esco, JFMK 2026; Plews et al.
# 2013/2014): lnRMSSD, judged as a 7-day rolling mean and 7-day CV rather
# than single days. Plews et al. (IJSPP 2014) found ~3 readings a week
# enough for a valid weekly mean, so missing days are expected and handled:
# the weekly values are only reported with >= 3 readings in the last 7 days,
# and readiness only uses today's reading when one exists.
MORNING_HRV_START_HOUR = 4  # local time window in which a recording counts as "morning"
MORNING_HRV_END_HOUR = 12
MORNING_HRV_MIN_SECONDS = 120  # 2-10 minute recordings; the walk-length activities are excluded
MORNING_HRV_MAX_SECONDS = 600
MORNING_HRV_MAX_MEAN_HR = 100  # seated rest; excludes a short morning jog
MORNING_HRV_STABILISE_SECONDS = 60  # first minute discarded while HR settles
MORNING_HRV_MIN_ANALYSED_SECONDS = 60
MORNING_HRV_MAX_PCT_CORRECTED = 5.0
MORNING_HRV_WEEKLY_MIN_READINGS = 3


class MorningHrvReading(BaseModel):
    date: str  # local date of the recording
    activity_id: str
    start_local: str
    duration_seconds: float
    analysed_seconds: float
    mean_hr: float
    pct_beats_corrected: float
    rmssd_ms: Optional[float] = None
    ln_rmssd: Optional[float] = None
    skipped_reason: Optional[str] = None


class MorningHrvResponse(BaseModel):
    days: int
    readings: list[MorningHrvReading]  # one per day (the first morning recording), oldest first
    valid_reading_count: int
    last_7_days_count: int
    weekly_sufficient: bool  # >= MORNING_HRV_WEEKLY_MIN_READINGS in the last 7 days
    ln_rmssd_7d_mean: Optional[float] = None
    ln_rmssd_7d_cv_pct: Optional[float] = None
    note: str


def _rr_activity_summaries(days: int) -> list[tuple[str, datetime, int, float]]:
    """(activity_id, first-beat time UTC, beat count, total seconds) for each
    activity with R-R data in the last `days` days."""
    summaries = db.tag_summaries(RR_MEASUREMENT, "RRInterval", "ActivityID", timedelta(days=days))
    out = [(aid, start, count, total) for aid, (start, count, total) in summaries.items()]
    return sorted(out, key=lambda t: t[1])


def compute_morning_rmssd(rr: list[float]) -> tuple[Optional[float], float, float, Optional[str]]:
    """RMSSD (ms) of a seated recording after dropping the first minute.
    Returns (rmssd_ms or None, analysed seconds, pct corrected, skip reason)."""
    t = 0.0
    start_idx = len(rr)
    for i, v in enumerate(rr):
        if t >= MORNING_HRV_STABILISE_SECONDS:
            start_idx = i
            break
        t += v
    corrected, flags, _ = correct_rr_artifacts(rr)
    seg, seg_flags = corrected[start_idx:], flags[start_idx:]
    analysed = sum(seg)
    pct = round(100 * sum(seg_flags) / len(seg_flags), 2) if seg_flags else 0.0
    if analysed < MORNING_HRV_MIN_ANALYSED_SECONDS or len(seg) < 3:
        return None, analysed, pct, f"only {analysed:.0f} s after the first minute (< {MORNING_HRV_MIN_ANALYSED_SECONDS} s)"
    if pct > MORNING_HRV_MAX_PCT_CORRECTED:
        return None, analysed, pct, f"{pct}% beats corrected (> {MORNING_HRV_MAX_PCT_CORRECTED}%)"
    diffs = [(b - a) * 1000 for a, b in zip(seg, seg[1:])]
    rmssd = math.sqrt(sum(d * d for d in diffs) / len(diffs))
    return rmssd, analysed, pct, None


def collect_morning_hrv(days: int) -> list[MorningHrvReading]:
    tz = ZoneInfo(LOCAL_TZ)
    by_date: dict[str, MorningHrvReading] = {}
    for aid, start_utc, count, total in _rr_activity_summaries(days):
        local = start_utc.astimezone(tz)
        if not (MORNING_HRV_START_HOUR <= local.hour < MORNING_HRV_END_HOUR):
            continue
        if not (MORNING_HRV_MIN_SECONDS <= total <= MORNING_HRV_MAX_SECONDS):
            continue
        mean_hr = 60 * count / total
        if mean_hr > MORNING_HRV_MAX_MEAN_HR:
            continue
        date = local.date().isoformat()
        if date in by_date:
            continue  # first morning recording of the day only
        _, rr = _fetch_rr_series(int(aid))
        rmssd, analysed, pct, reason = compute_morning_rmssd(rr)
        by_date[date] = MorningHrvReading(
            date=date,
            activity_id=aid,
            start_local=local.strftime("%Y-%m-%d %H:%M"),
            duration_seconds=round(total, 1),
            analysed_seconds=round(analysed, 1),
            mean_hr=round(mean_hr, 1),
            pct_beats_corrected=pct,
            rmssd_ms=round(rmssd, 2) if rmssd is not None else None,
            ln_rmssd=round(math.log(rmssd), 4) if rmssd else None,
            skipped_reason=reason,
        )
    return [by_date[d] for d in sorted(by_date)]


@app.get("/health-morning-hrv", response_model=MorningHrvResponse)
def get_health_morning_hrv(days: int = Query(30, ge=7, le=365, description="Look-back window in days")):
    """Morning HRV from short seated chest-strap (HRM-200) recordings - ECG
    beat timing, more trustworthy as an absolute number than the watch's
    overnight wrist HRV. A recording counts when it starts 04:00-12:00 local,
    lasts 2-10 minutes and averages under 100 bpm; the first is used if
    there are several that day. The first minute is discarded while HR
    settles; the rest is artifact-corrected and skipped if > 5% of beats
    needed correction. Reports RMSSD (ms) and lnRMSSD per day over the last
    `days` days, plus the 7-day mean and 7-day CV (SD/mean x 100) of
    lnRMSSD - only when there are >= 3 readings in the last 7 days
    (weekly_sufficient; Plews et al. 2014 found ~3 a week enough). Missing
    days are normal and not an error."""
    readings = collect_morning_hrv(days)
    valid = [r for r in readings if r.ln_rmssd is not None]
    cutoff = (datetime.now(ZoneInfo(LOCAL_TZ)).date() - timedelta(days=6)).isoformat()
    last7 = [r.ln_rmssd for r in valid if r.date >= cutoff and r.ln_rmssd is not None]
    sufficient = len(last7) >= MORNING_HRV_WEEKLY_MIN_READINGS
    mean7 = cv7 = None
    if sufficient:
        mean7 = statistics.mean(last7)
        cv7 = 100 * statistics.stdev(last7) / mean7 if len(last7) >= 2 and mean7 else None
    if not valid:
        note = (
            "No morning chest-strap HRV readings yet. Record 3-5 minutes seated with the HRM-200 soon after "
            "waking; about 3 mornings a week is enough for a weekly value."
        )
    elif not sufficient:
        note = (
            f"{len(last7)} reading(s) in the last 7 days - at least {MORNING_HRV_WEEKLY_MIN_READINGS} are needed "
            "for a weekly mean and CV, so readiness falls back to wrist HRV except on days with a reading."
        )
    else:
        note = f"{len(last7)} readings in the last 7 days: weekly lnRMSSD mean and CV are valid."
    return MorningHrvResponse(
        days=days,
        readings=readings,
        valid_reading_count=len(valid),
        last_7_days_count=len(last7),
        weekly_sufficient=sufficient,
        ln_rmssd_7d_mean=round(mean7, 4) if mean7 is not None else None,
        ln_rmssd_7d_cv_pct=round(cv7, 2) if cv7 is not None else None,
        note=note,
    )


class HeartVitalsRequest(BaseModel):
    posture: Literal["sitting", "standing"]
    systolic: float
    diastolic: float
    pulse: float
    timestamp: Optional[str] = None  # ISO 8601; defaults to now


# AHA/ACC blood pressure categories. The four categories and thresholds
# come from the 2017 guideline (Whelton et al. 2018, Hypertension
# 71(6):e13-e115) and were kept unchanged by the 2025 AHA/ACC High Blood
# Pressure Guideline (Aug 2025). The category is whichever of
# systolic/diastolic falls into the HIGHER category - e.g. 128/85 is Stage 1
# (from diastolic, since 128 alone would only be Elevated).
# >180 and/or >120 is labelled "Severe Hypertension", the 2025 guideline's
# term (it replaced "hypertensive urgency"; this code called it
# "Hypertensive Crisis" before that). Without symptoms or organ damage
# the guideline treats it as an outpatient issue, with timely evaluation and
# oral treatment, not an emergency. Symptoms (chest pain, vision change,
# confusion, weakness) make it a hypertensive emergency, which this function
# can't know about - so don't over-alarm on the number in isolation.
# The 2025 guideline also sets a treatment target under 130/80 and asks
# that home readings use a validated cuff (validatebp.org).
BPCategory = Literal["Normal", "Elevated", "Stage 1 Hypertension", "Stage 2 Hypertension", "Severe Hypertension"]


def classify_bp_category(systolic: float, diastolic: float) -> BPCategory:
    if systolic > 180 or diastolic > 120:
        return "Severe Hypertension"
    if systolic >= 140 or diastolic >= 90:
        return "Stage 2 Hypertension"
    if systolic >= 130 or diastolic >= 80:
        return "Stage 1 Hypertension"
    if systolic >= 120:
        return "Elevated"
    return "Normal"


class OrthostaticCheck(BaseModel):
    paired_reading_found: bool
    paired_posture: Optional[Literal["sitting", "standing"]] = None
    paired_timestamp: Optional[str] = None
    minutes_apart: Optional[float] = None
    systolic_delta: Optional[float] = None
    diastolic_delta: Optional[float] = None
    pulse_delta: Optional[float] = None
    is_orthostatic_hypotension: Optional[bool] = None  # blood pressure only
    is_postural_pulse_rise: Optional[bool] = None  # a separate finding, with or without a BP drop
    note: Optional[str] = None


class HeartVitalsResponse(BaseModel):
    success: bool
    posture: str
    systolic: float
    diastolic: float
    pulse: float
    timestamp: str
    orthostatic_check: OrthostaticCheck
    # Single-reading category only - informational, NOT the clinically
    # meaningful diagnostic signal. AHA/AMA home-monitoring guidance bases
    # a real diagnosis on a MEAN of duplicate readings twice daily over 7
    # days (threshold >=135/85), not one cuff reading - see
    # rolling_avg_category on /heart-vitals-history for that.
    single_reading_category: BPCategory


# Orthostatic hypotension (Freeman et al. 2011 consensus statement): a drop
# of >=20 mmHg systolic OR >=10 mmHg diastolic within 3 minutes of standing.
# A pulse rise of >=30 bpm is a different finding (the statement uses it for
# postural tachycardia), so it is reported on its own and never as
# hypotension. Since readings here are manually logged (not continuous
# monitoring), ORTHOSTATIC_PAIR_WINDOW_MINUTES
# is deliberately more forgiving than the clinical ~3-minute test window -
# it's the cutoff for treating two manually-logged readings as "the same
# measurement session" at all, not a claim that this replicates the formal
# clinical test protocol.
ORTHOSTATIC_SYSTOLIC_DROP_THRESHOLD = 20
ORTHOSTATIC_DIASTOLIC_DROP_THRESHOLD = 10
ORTHOSTATIC_PULSE_RISE_THRESHOLD = 30
ORTHOSTATIC_PAIR_WINDOW_MINUTES = 15


def find_paired_heart_vitals_reading(posture: str, ts: datetime) -> Optional[dict]:
    """Look for the opposite-posture reading closest in time to `ts`, within
    ORTHOSTATIC_PAIR_WINDOW_MINUTES. Returns None if none found - the
    orthostatic delta is only meaningful for readings actually taken as a
    single sit-then-stand session, not any two readings that happen to
    fall on the same calendar day."""
    opposite_posture = "standing" if posture == "sitting" else "sitting"
    window_start_ns = int((ts - timedelta(minutes=ORTHOSTATIC_PAIR_WINDOW_MINUTES)).timestamp() * 1_000_000_000)
    window_end_ns = int((ts + timedelta(minutes=ORTHOSTATIC_PAIR_WINDOW_MINUTES)).timestamp() * 1_000_000_000)
    try:
        rows = db.select_rows(
            BP_MEASUREMENT,
            ["systolic", "diastolic", "pulse"],
            tags={"posture": opposite_posture},
            start_ns=window_start_ns,
            end_ns=window_end_ns,
        )
    except db.DatabaseError:
        return None
    if not rows:
        return None

    # Closest in time to the just-logged reading, not just the first match.
    ts_ns = int(ts.timestamp() * 1_000_000_000)
    best = None
    best_diff = None
    for row in rows:
        time_ns, systolic, diastolic, pulse = row["time_ns"], row["systolic"], row["diastolic"], row["pulse"]
        diff = abs(time_ns - ts_ns)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            candidate_ts = datetime.fromtimestamp(time_ns / 1_000_000_000, tz=timezone.utc)
            best = {
                "timestamp": candidate_ts.isoformat(),
                "systolic": systolic,
                "diastolic": diastolic,
                "pulse": pulse,
                "diff_seconds": diff / 1_000_000_000,
            }
    return best


def compute_orthostatic_check(
    posture: str, systolic: float, diastolic: float, pulse: float, ts: datetime
) -> OrthostaticCheck:
    paired = find_paired_heart_vitals_reading(posture, ts)
    if paired is None:
        return OrthostaticCheck(
            paired_reading_found=False,
            note=f"No {'standing' if posture == 'sitting' else 'sitting'} reading within {ORTHOSTATIC_PAIR_WINDOW_MINUTES} minutes - orthostatic comparison needs both readings taken close together.",
        )

    minutes_apart = round(paired["diff_seconds"] / 60, 1)
    # Delta is always expressed as "standing minus sitting" regardless of
    # which one was just logged, so the sign is consistent: a real
    # orthostatic drop is always a NEGATIVE systolic delta and a POSITIVE
    # pulse delta, matching the clinical convention.
    if posture == "sitting":
        systolic_delta = paired["systolic"] - systolic
        diastolic_delta = paired["diastolic"] - diastolic
        pulse_delta = paired["pulse"] - pulse
    else:
        systolic_delta = systolic - paired["systolic"]
        diastolic_delta = diastolic - paired["diastolic"]
        pulse_delta = pulse - paired["pulse"]

    is_orthostatic = (
        systolic_delta <= -ORTHOSTATIC_SYSTOLIC_DROP_THRESHOLD
        or diastolic_delta <= -ORTHOSTATIC_DIASTOLIC_DROP_THRESHOLD
    )
    is_pulse_rise = pulse_delta >= ORTHOSTATIC_PULSE_RISE_THRESHOLD

    return OrthostaticCheck(
        paired_reading_found=True,
        paired_posture="standing" if posture == "sitting" else "sitting",
        paired_timestamp=paired["timestamp"],
        minutes_apart=minutes_apart,
        systolic_delta=round(systolic_delta, 1),
        diastolic_delta=round(diastolic_delta, 1),
        pulse_delta=round(pulse_delta, 1),
        is_orthostatic_hypotension=is_orthostatic,
        is_postural_pulse_rise=is_pulse_rise,
        note=(
            f"On standing, systolic changed by {systolic_delta:+.0f} mmHg, diastolic by {diastolic_delta:+.0f} mmHg "
            f"and pulse by {pulse_delta:+.0f} bpm. Blood pressure {'meets' if is_orthostatic else 'is below'} the "
            f"orthostatic hypotension threshold (a drop of {ORTHOSTATIC_SYSTOLIC_DROP_THRESHOLD}+ systolic or "
            f"{ORTHOSTATIC_DIASTOLIC_DROP_THRESHOLD}+ diastolic)."
            + (
                f" The pulse rise reaches {ORTHOSTATIC_PULSE_RISE_THRESHOLD} bpm, a separate finding worth mentioning "
                "to a clinician if it keeps happening or you feel lightheaded."
                if is_pulse_rise else ""
            )
        ),
    )


@app.post("/heart-vitals", response_model=HeartVitalsResponse)
def log_heart_vitals(req: HeartVitalsRequest):
    """Log a manually-taken blood pressure + pulse reading (for example
    from a voice assistant: "log sitting blood pressure X over Y pulse Z").
    Written to the HeartVitalsManual measurement, tagged by posture. When a reading
    of the OPPOSITE posture exists within ORTHOSTATIC_PAIR_WINDOW_MINUTES,
    also computes and returns the orthostatic delta - this is the actual
    clinical reason to take both a sitting and standing reading, not just
    "nice to have both.\""""
    if req.systolic <= 0 or req.diastolic <= 0 or req.pulse <= 0:
        raise HTTPException(status_code=422, detail="systolic, diastolic, and pulse must all be positive numbers.")
    if req.diastolic >= req.systolic:
        raise HTTPException(status_code=422, detail=f"Diastolic ({req.diastolic}) must be less than systolic ({req.systolic}) - check the reading.")

    if req.timestamp is not None:
        try:
            ts = datetime.fromisoformat(req.timestamp.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid timestamp '{req.timestamp}' - expected ISO 8601.")
    else:
        ts = datetime.now(timezone.utc)

    ts_ns = int(ts.timestamp() * 1_000_000_000)
    db.write_points(
        BP_MEASUREMENT,
        [(ts_ns, {"posture": req.posture},
          {"systolic": float(req.systolic), "diastolic": float(req.diastolic), "pulse": float(req.pulse)})],
    )

    orthostatic_check = compute_orthostatic_check(req.posture, req.systolic, req.diastolic, req.pulse, ts)

    return HeartVitalsResponse(
        success=True,
        posture=req.posture,
        systolic=req.systolic,
        diastolic=req.diastolic,
        pulse=req.pulse,
        timestamp=ts.isoformat(),
        orthostatic_check=orthostatic_check,
        single_reading_category=classify_bp_category(req.systolic, req.diastolic),
    )


class HeartVitalsHistoryEntry(BaseModel):
    timestamp: str
    posture: str
    systolic: float
    diastolic: float
    pulse: float
    orthostatic_check: OrthostaticCheck
    # Single-reading category - see HeartVitalsResponse's field for the
    # same "informational, not diagnostic" caveat.
    single_reading_category: BPCategory


class HeartVitalsHistoryResponse(BaseModel):
    days: int
    readings: list[HeartVitalsHistoryEntry]
    orthostatic_hypotension_flagged_count: int
    postural_pulse_rise_flagged_count: int
    # The clinically-meaningful signal per AHA/AMA home-monitoring guidance
    # (mean of readings over the window, not a single reading) - one
    # category per posture, keyed "sitting"/"standing". None if a posture
    # has no readings in the window at all.
    rolling_avg_category_by_posture: dict[str, Optional[BPCategory]]
    rolling_avg_systolic_by_posture: dict[str, Optional[float]]
    rolling_avg_diastolic_by_posture: dict[str, Optional[float]]


@app.get("/heart-vitals-history", response_model=HeartVitalsHistoryResponse)
def get_heart_vitals_history(
    days: int = Query(7, gt=0, le=730, description="How many days back to list readings"),
):
    """List every logged BP/pulse reading in the window, each with its own
    orthostatic check re-derived against its paired opposite-posture
    reading (if any) - lets a caller (the weekly summary) ask "was
    orthostatic hypotension flagged at all this week?" without re-deriving
    the pairing logic itself. Also computes the rolling-average BP category
    per posture (AHA/AMA home-monitoring guidance: a real diagnostic
    threshold is based on a MEAN of readings, not a single one) alongside
    each individual reading's own single-reading category."""
    rows = db.select_rows(BP_MEASUREMENT, ["posture", "systolic", "diastolic", "pulse"], since=timedelta(days=days))
    readings = []
    flagged_count = 0
    pulse_rise_count = 0
    values_by_posture: dict[str, list[tuple[float, float]]] = {"sitting": [], "standing": []}
    if rows:
        for row in rows:
            time_ns, posture = row["time_ns"], row["posture"]
            systolic, diastolic, pulse = row["systolic"], row["diastolic"], row["pulse"]
            ts = datetime.fromtimestamp(time_ns / 1_000_000_000, tz=timezone.utc)
            oc = compute_orthostatic_check(posture, systolic, diastolic, pulse, ts)
            if oc.is_orthostatic_hypotension:
                flagged_count += 1
            if oc.is_postural_pulse_rise:
                pulse_rise_count += 1
            values_by_posture.setdefault(posture, []).append((systolic, diastolic))
            readings.append(
                HeartVitalsHistoryEntry(
                    timestamp=ts.isoformat(),
                    posture=posture,
                    systolic=systolic,
                    diastolic=diastolic,
                    pulse=pulse,
                    orthostatic_check=oc,
                    single_reading_category=classify_bp_category(systolic, diastolic),
                )
            )

    rolling_avg_category_by_posture: dict[str, Optional[BPCategory]] = {}
    rolling_avg_systolic_by_posture: dict[str, Optional[float]] = {}
    rolling_avg_diastolic_by_posture: dict[str, Optional[float]] = {}
    for posture, pairs in values_by_posture.items():
        if not pairs:
            rolling_avg_category_by_posture[posture] = None
            rolling_avg_systolic_by_posture[posture] = None
            rolling_avg_diastolic_by_posture[posture] = None
            continue
        mean_systolic = sum(s for s, _ in pairs) / len(pairs)
        mean_diastolic = sum(d for _, d in pairs) / len(pairs)
        rolling_avg_systolic_by_posture[posture] = round(mean_systolic, 1)
        rolling_avg_diastolic_by_posture[posture] = round(mean_diastolic, 1)
        rolling_avg_category_by_posture[posture] = classify_bp_category(mean_systolic, mean_diastolic)

    # Each orthostatic pair produces two flagged entries (the sitting side
    # and the standing side both compute the same check) - halve the raw
    # count so "how many times was this flagged" reflects distinct events,
    # not double-counted readings.
    return HeartVitalsHistoryResponse(
        days=days,
        readings=readings,
        orthostatic_hypotension_flagged_count=flagged_count // 2,
        postural_pulse_rise_flagged_count=pulse_rise_count // 2,
        rolling_avg_category_by_posture=rolling_avg_category_by_posture,
        rolling_avg_systolic_by_posture=rolling_avg_systolic_by_posture,
        rolling_avg_diastolic_by_posture=rolling_avg_diastolic_by_posture,
    )


class DeletedReading(BaseModel):
    timestamp: str
    posture: str
    systolic: float
    diastolic: float
    pulse: float


class DeleteHeartVitalsResponse(BaseModel):
    success: bool
    deleted: list[DeletedReading]
    message: str


def _find_most_recent_heart_vitals(posture: Optional[str] = None) -> Optional[dict]:
    """Most recent blood-pressure reading, optionally of one posture."""
    rows = db.select_rows(
        BP_MEASUREMENT,
        ["posture", "systolic", "diastolic", "pulse"],
        tags={"posture": posture} if posture else None,
        descending=True,
        limit=1,
    )
    return rows[0] if rows else None


def _delete_heart_vitals_point(time_ns: int, posture: str) -> None:
    """Time + posture identify one reading: one posture can't log two
    readings at the same instant."""
    db.delete_point(BP_MEASUREMENT, time_ns, {"posture": posture})


@app.delete("/heart-vitals/last", response_model=DeleteHeartVitalsResponse)
def delete_last_heart_vitals(
    posture: Literal["sitting", "standing"] = Query(..., description="Which posture's most recent reading to delete"),
):
    """Deletes the single most recent reading of the given posture - for
    correcting a mistyped or misheard number ("remove last sitting
    reading"), not for general data cleanup."""
    found = _find_most_recent_heart_vitals(posture)
    if found is None:
        raise HTTPException(status_code=404, detail=f"No {posture} readings found to delete.")

    _delete_heart_vitals_point(found["time_ns"], found["posture"])
    ts = datetime.fromtimestamp(found["time_ns"] / 1_000_000_000, tz=timezone.utc)

    return DeleteHeartVitalsResponse(
        success=True,
        deleted=[
            DeletedReading(
                timestamp=ts.isoformat(),
                posture=found["posture"],
                systolic=found["systolic"],
                diastolic=found["diastolic"],
                pulse=found["pulse"],
            )
        ],
        message=f"Removed {posture} reading: {found['systolic']:.0f} over {found['diastolic']:.0f}, pulse {found['pulse']:.0f}.",
    )


@app.delete("/heart-vitals/last-pair", response_model=DeleteHeartVitalsResponse)
def delete_last_heart_vitals_pair():
    """Deletes the most recent measurement session - for correcting an entire
    mis-logged session ("remove last pair of readings") rather than deleting
    each posture one at a time. That is the newest reading, plus the newest
    one of the other posture only if the two were taken within
    ORTHOSTATIC_PAIR_WINDOW_MINUTES of each other. If the newest reading has
    no partner that close, only that one is deleted."""
    sitting = _find_most_recent_heart_vitals("sitting")
    standing = _find_most_recent_heart_vitals("standing")

    if sitting is None and standing is None:
        raise HTTPException(status_code=404, detail="No readings found to delete.")

    found_readings = [found for found in (sitting, standing) if found is not None]
    newest_ns = max(found["time_ns"] for found in found_readings)
    window_ns = ORTHOSTATIC_PAIR_WINDOW_MINUTES * 60 * 1_000_000_000

    deleted = []
    for found in found_readings:
        if newest_ns - found["time_ns"] > window_ns:
            continue  # from an earlier session, not part of this pair
        _delete_heart_vitals_point(found["time_ns"], found["posture"])
        ts = datetime.fromtimestamp(found["time_ns"] / 1_000_000_000, tz=timezone.utc)
        deleted.append(
            DeletedReading(
                timestamp=ts.isoformat(),
                posture=found["posture"],
                systolic=found["systolic"],
                diastolic=found["diastolic"],
                pulse=found["pulse"],
            )
        )

    parts = [f"{d.posture} {d.systolic:.0f} over {d.diastolic:.0f}, pulse {d.pulse:.0f}" for d in deleted]
    return DeleteHeartVitalsResponse(
        success=True,
        deleted=deleted,
        message="Removed " + " and ".join(parts) + ".",
    )


def _fetch_rr_series(activity_id: Optional[int]) -> tuple[str, list[float]]:
    """Shared by /health-sample-entropy, /health-dfa-alpha1 and morning HRV:
    the R-R intervals (seconds, in order) that rr_extractor.py wrote for an
    activity. Those only exist when the activity was recorded with an ECG
    chest strap such as the Garmin HRM-200, not a wrist sensor. Defaults to
    the most recent activity with R-R data."""
    if activity_id is None:
        latest = db.latest_tag_value(RR_MEASUREMENT, "RRInterval", "ActivityID")
        if latest is None:
            raise HTTPException(status_code=404, detail=f"No {RR_MEASUREMENT} data found for any activity.")
        activity_id = int(latest)
    points = db.series(RR_MEASUREMENT, "RRInterval", tag=("ActivityID", str(activity_id)))
    if not points:
        raise HTTPException(
            status_code=404,
            detail=f"No {RR_MEASUREMENT} data found for activity_id={activity_id} - "
            "this activity may not have been recorded with a chest-strap heart rate monitor (R-R interval "
            "data only exists for ECG-based straps like the Garmin HRM-200, not wrist-only sensors).",
        )
    return str(activity_id), [float(v) for _, v in points]


def _lookup_activity_selector(activity_id: str) -> Optional[str]:
    """garmin-grafana tags each ActivityGPS point with a readable
    ActivitySelector (e.g. "20260713T003933UTC-walking"), which its Grafana
    activity picker is built from. Reported alongside the numeric
    activity_id so a caller can tag its own writes with the same value."""
    try:
        values = db.distinct_tag_values(["ActivityGPS"], "ActivitySelector", tags={"ActivityID": str(activity_id)})
    except db.DatabaseError:
        return None
    return values[0] if values else None


# R-R artifact correction. Missed or extra beats and
# ectopics push DFA alpha1 and SampEn a long way even at ~1% prevalence, and
# neither endpoint filtered them before. Correction happens at READ time so
# the raw HRV_RR_Intervals stay untouched and the method can change later.
# Method: compare each beat with the median of the surrounding 30 beats
# (15 each side, the beat itself excluded); a beat more than 10% away is
# replaced by that local median. Window/threshold follow De Maeseneer et al.
# (bioRxiv, Feb 2026), who used a 30-beat window, +/-10%, max 10 corrections
# in a row. Replacement keeps the beat count, so windows stay aligned.
RR_ARTIFACT_WINDOW_BEATS = 30
RR_ARTIFACT_THRESHOLD = 0.10
RR_ARTIFACT_MAX_RUN = 10  # longer runs are bad signal, not isolated artifacts


def correct_rr_artifacts(rr: list[float]) -> tuple[list[float], list[bool], int]:
    """Returns (corrected series, per-beat corrected flags, longest run of
    consecutive corrections). The median is taken over the ORIGINAL values,
    so one corrected beat never shifts the median used for its neighbours."""
    n = len(rr)
    half = RR_ARTIFACT_WINDOW_BEATS // 2
    corrected = list(rr)
    flags = [False] * n
    longest_run = run = 0
    for i in range(n):
        neighbours = rr[max(0, i - half):i] + rr[i + 1:min(n, i + half + 1)]
        if not neighbours:
            continue
        med = statistics.median(neighbours)
        if med > 0 and abs(rr[i] - med) / med > RR_ARTIFACT_THRESHOLD:
            corrected[i] = med
            flags[i] = True
            run += 1
            longest_run = max(longest_run, run)
        else:
            run = 0
    return corrected, flags, longest_run


def compute_sample_entropy(rr: list[float], m: int, r: float) -> Optional[float]:
    """Richman & Moorman 2000. Template vectors of length m (Chebyshev
    distance, self-matches excluded, which is what distinguishes SampEn from
    Approximate Entropy). B = matching pairs of length-m templates, A =
    matching pairs of length-(m+1) templates. SampEn = -ln(A/B).

    Two templates can only match if their first values do, so templates are
    visited in order of first value and each is checked only against those
    within r of it, instead of against every other one."""
    n = len(rr)
    order = sorted(range(n - m + 1), key=rr.__getitem__)
    b_count = a_count = 0
    for position, i in enumerate(order):
        first = rr[i]
        for other in range(position + 1, len(order)):
            j = order[other]
            if rr[j] - first >= r:
                break
            for k in range(1, m):
                if abs(rr[i + k] - rr[j + k]) >= r:
                    break
            else:
                b_count += 1
                if i + m < n and j + m < n and abs(rr[i + m] - rr[j + m]) < r:
                    a_count += 1

    if b_count == 0 or a_count == 0:
        return None  # undefined - no matches found at this tolerance
    return -math.log(a_count / b_count)


SAMPLE_ENTROPY_M = 2  # standard embedding dimension for HRV analysis
SAMPLE_ENTROPY_R_FACTOR = 0.2  # standard tolerance factor (0.2 x SD of the R-R series)
SAMPLE_ENTROPY_MIN_POINTS = 100  # below this, template-matching counts are too unstable to trust


class SampleEntropyResponse(BaseModel):
    activity_id: str
    activity_selector: Optional[str] = None
    point_count: int
    pct_beats_corrected: float
    sample_entropy: Optional[float]
    m: int
    r: float
    interpretation: str


@app.get("/health-sample-entropy", response_model=SampleEntropyResponse)
def get_health_sample_entropy(
    activity_id: Optional[int] = Query(
        None, description="Specific Garmin Activity ID - defaults to the most recent activity with R-R interval data"
    ),
):
    """Sample Entropy of the R-R interval series for a recorded activity -
    measures how UNPREDICTABLE the beat-to-beat timing pattern is, a
    genuinely different question from HRV magnitude (how MUCH variation
    exists). Requires real R-R interval data (see garmin-rr-extractor -
    only available for chest-strap-recorded activities like the Garmin
    HRM-200, not wrist-only sensors). 422s below SAMPLE_ENTROPY_MIN_POINTS
    - too few points make the template-match counts statistically
    unreliable. Computed on the artifact-corrected series (see
    correct_rr_artifacts); pct_beats_corrected reports how much was fixed.
    Window: the whole activity, one value; no baseline comparison."""
    resolved_id, rr = _fetch_rr_series(activity_id)
    if len(rr) < SAMPLE_ENTROPY_MIN_POINTS:
        raise HTTPException(
            status_code=422,
            detail=f"Only {len(rr)} R-R interval(s) found for activity_id={resolved_id} - need at least "
            f"{SAMPLE_ENTROPY_MIN_POINTS} for a statistically meaningful Sample Entropy calculation.",
        )

    rr, flags, _ = correct_rr_artifacts(rr)
    pct_corrected = round(100 * sum(flags) / len(flags), 2)
    sd = statistics.stdev(rr)
    r_tolerance = SAMPLE_ENTROPY_R_FACTOR * sd
    sampen = compute_sample_entropy(rr, SAMPLE_ENTROPY_M, r_tolerance)

    if sampen is None:
        interpretation = (
            "No matching templates found at this tolerance - the R-R series may be too short, too regular, "
            "or too noisy for a meaningful Sample Entropy estimate."
        )
    elif sampen < 0.5:
        interpretation = f"Low entropy ({sampen:.3f}) - a relatively regular, predictable beat-to-beat pattern."
    elif sampen < 1.5:
        interpretation = f"Moderate entropy ({sampen:.3f}) - a typical mix of regularity and variability."
    else:
        interpretation = f"High entropy ({sampen:.3f}) - a relatively unpredictable, complex beat-to-beat pattern."

    return SampleEntropyResponse(
        activity_id=resolved_id,
        activity_selector=_lookup_activity_selector(resolved_id),
        point_count=len(rr),
        pct_beats_corrected=pct_corrected,
        sample_entropy=round(sampen, 4) if sampen is not None else None,
        m=SAMPLE_ENTROPY_M,
        r=round(r_tolerance, 4),
        interpretation=interpretation,
    )


DFA_ALPHA1_MIN_BOX = 4  # beats - alpha1's short-term box-size range (NOT generic DFA's wider range)
DFA_ALPHA1_MAX_BOX = 16  # beats
DFA_ALPHA1_MIN_POINTS = 200  # whole-activity minimum: enough points for several box sizes across 4-16 beats

# Rolling-window alpha1. A single whole-activity alpha1
# averages over every intensity in the session, so it is not a threshold
# marker. The established method (Rogers & Gronwald et al. 2021) computes
# alpha1 over 2-minute windows; De Maeseneer et al. (bioRxiv, Feb 2026)
# found shorter windows unreliable at LOW intensity (30 s ICC 0.02, 1 min
# 0.37), which is where easy walks sit, so 2 minutes is used throughout.
# Windows are stepped every 30 s and need their own beat minimum: 2 minutes
# at a walking HR is ~160-240 beats, under the whole-activity 200.
DFA_WINDOW_SECONDS = 120
DFA_WINDOW_STEP_SECONDS = 30
DFA_WINDOW_MIN_BEATS = 100  # 4-16 beat boxes need >= 64 beats; 100 keeps the slope stable
DFA_WINDOW_MAX_PCT_CORRECTED = 5.0  # windows with more corrected beats than this are skipped
# ~0.75 is the commonly cited VT1 (aerobic threshold) marker. At group level
# alpha1 tracks the ventilatory threshold, but individual agreement is
# weaker (Physiology International 2026), so treat a crossing as a personal
# starting estimate to confirm over several sessions, not a fixed line.
DFA_ALPHA1_VT1_MARKER = 0.75
# A single 2-minute window can dip below 0.75 on noise (seen on the
# 2026-07-13 walk: one window at 0.67 between 0.86 and 0.97). A crossing
# counts only when this many CONSECUTIVE valid windows are all below the
# marker - with 30 s steps, 3 windows span 3 minutes of data.
DFA_VT1_MIN_CONSECUTIVE_WINDOWS = 3


def compute_dfa_alpha1(rr: list[float]) -> tuple[Optional[float], list[int]]:
    """DFA short-term scaling exponent over box sizes 4-16 beats. Returns
    (alpha1 or None, box sizes actually used). Formula checked against
    several independent sources (Peng et al. 1995)."""
    mean_rr = statistics.mean(rr)
    profile = []
    cumulative = 0.0
    for v in rr:
        cumulative += v - mean_rr
        profile.append(cumulative)

    box_sizes = [n for n in range(DFA_ALPHA1_MIN_BOX, DFA_ALPHA1_MAX_BOX + 1) if len(profile) // n >= 4]
    log_n: list[float] = []
    log_f: list[float] = []
    for n in box_sizes:
        num_segments = len(profile) // n
        squared_residuals: list[float] = []
        xs = list(range(n))
        mean_x = statistics.mean(xs)
        denom_x = sum((x - mean_x) ** 2 for x in xs)
        if denom_x == 0:
            continue
        for seg_idx in range(num_segments):
            segment = profile[seg_idx * n:(seg_idx + 1) * n]
            mean_y = statistics.mean(segment)
            slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, segment)) / denom_x
            intercept = mean_y - slope * mean_x
            for x, y in zip(xs, segment):
                squared_residuals.append((y - (slope * x + intercept)) ** 2)
        if not squared_residuals:
            continue
        f_n = math.sqrt(sum(squared_residuals) / len(squared_residuals))
        if f_n > 0:
            log_n.append(math.log(n))
            log_f.append(math.log(f_n))

    if len(log_n) < 2:
        return None, []
    mean_log_n = statistics.mean(log_n)
    mean_log_f = statistics.mean(log_f)
    denom = sum((x - mean_log_n) ** 2 for x in log_n)
    if denom == 0:
        return None, box_sizes
    alpha1 = sum((x - mean_log_n) * (y - mean_log_f) for x, y in zip(log_n, log_f)) / denom
    return alpha1, box_sizes


class DFAWindow(BaseModel):
    start_seconds: float  # offset from the first beat of the activity
    end_seconds: float
    beats: int
    mean_hr: float
    pct_beats_corrected: float
    dfa_alpha1: Optional[float]
    skipped_reason: Optional[str] = None


class DFAAlpha1Response(BaseModel):
    activity_id: str
    activity_selector: Optional[str] = None
    point_count: int
    pct_beats_corrected: float
    longest_correction_run: int
    dfa_alpha1: Optional[float]  # whole activity, artifact-corrected
    dfa_alpha1_uncorrected: Optional[float]
    box_sizes_used: list[int]
    window_seconds: int
    windows: list[DFAWindow]
    valid_window_count: int
    vt1_marker: float
    vt1_marker_reached: bool
    hr_at_first_vt1_crossing: Optional[float]  # mean HR of the first qualifying run of windows
    lowest_window_alpha1: Optional[float]
    lowest_window_hr: Optional[float]
    interpretation: str


def _rolling_dfa_windows(rr: list[float], flags: list[bool]) -> list[DFAWindow]:
    times = []
    t = 0.0
    for v in rr:
        times.append(t)  # start time of each beat
        t += v
    total = t
    windows: list[DFAWindow] = []
    start = 0.0
    lo = 0
    while start + DFA_WINDOW_SECONDS <= total + 1e-9:
        end = start + DFA_WINDOW_SECONDS
        while lo < len(times) and times[lo] < start:
            lo += 1
        hi = lo
        while hi < len(times) and times[hi] < end:
            hi += 1
        seg, seg_flags = rr[lo:hi], flags[lo:hi]
        beats = len(seg)
        if beats == 0:
            start += DFA_WINDOW_STEP_SECONDS
            continue
        pct = round(100 * sum(seg_flags) / beats, 2)
        mean_hr = round(60 / statistics.mean(seg), 1)
        alpha1: Optional[float] = None
        reason: Optional[str] = None
        run = longest = 0
        for flagged in seg_flags:
            run = run + 1 if flagged else 0
            longest = max(longest, run)
        if beats < DFA_WINDOW_MIN_BEATS:
            reason = f"only {beats} beats (< {DFA_WINDOW_MIN_BEATS})"
        elif longest > RR_ARTIFACT_MAX_RUN:
            reason = f"{longest} corrected beats in a row (> {RR_ARTIFACT_MAX_RUN}) - signal loss, not artifacts"
        elif pct > DFA_WINDOW_MAX_PCT_CORRECTED:
            reason = f"{pct}% beats corrected (> {DFA_WINDOW_MAX_PCT_CORRECTED}%)"
        else:
            a, _ = compute_dfa_alpha1(seg)
            alpha1 = round(a, 4) if a is not None else None
            if alpha1 is None:
                reason = "not enough valid box sizes"
        windows.append(DFAWindow(
            start_seconds=round(start, 1), end_seconds=round(end, 1), beats=beats, mean_hr=mean_hr,
            pct_beats_corrected=pct, dfa_alpha1=alpha1, skipped_reason=reason,
        ))
        start += DFA_WINDOW_STEP_SECONDS
    return windows


@app.get("/health-dfa-alpha1", response_model=DFAAlpha1Response)
def get_health_dfa_alpha1(
    activity_id: Optional[int] = Query(
        None, description="Specific Garmin Activity ID - defaults to the most recent activity with R-R interval data"
    ),
):
    """DFA alpha1 (short-term fractal scaling exponent, 4-16 beat boxes) of
    one chest-strap-recorded activity's R-R intervals - a heart-rate-based
    proxy for the aerobic threshold (~0.75 is the commonly cited VT1
    marker). Different from Sample Entropy: this measures scaling
    structure, not predictability.

    Computed on the artifact-corrected series (see correct_rr_artifacts).
    Returns BOTH a whole-activity value (dfa_alpha1, one number over the
    whole session - not a threshold marker on its own) AND a rolling series
    (`windows`: 2-minute windows stepped every 30 s, each with its mean HR;
    windows with >5% corrected beats or too few beats are skipped with a
    reason). vt1_marker_reached / hr_at_first_vt1_crossing need alpha1
    below 0.75 in 3 consecutive windows (one dipping window is noise); the
    HR is their mean - a personal starting estimate, not a validated
    threshold. lowest_window_* report the single lowest window regardless. Requires R-R data from a chest
    strap (e.g. HRM-200); 422s below 200 beats. No baseline comparison."""
    resolved_id, raw_rr = _fetch_rr_series(activity_id)
    if len(raw_rr) < DFA_ALPHA1_MIN_POINTS:
        raise HTTPException(
            status_code=422,
            detail=f"Only {len(raw_rr)} R-R interval(s) found for activity_id={resolved_id} - need at least "
            f"{DFA_ALPHA1_MIN_POINTS} for a meaningful DFA alpha1 calculation across the 4-16 beat box range.",
        )

    rr, flags, longest_run = correct_rr_artifacts(raw_rr)
    pct_corrected = round(100 * sum(flags) / len(flags), 2)
    alpha1, box_sizes = compute_dfa_alpha1(rr)
    alpha1_raw, _ = compute_dfa_alpha1(raw_rr)
    windows = _rolling_dfa_windows(rr, flags)
    valid = [w for w in windows if w.dfa_alpha1 is not None]
    crossing_run: list[DFAWindow] = []
    run: list[DFAWindow] = []
    for w in windows:  # consecutive in time; a skipped window breaks the run
        if w.dfa_alpha1 is not None and w.dfa_alpha1 < DFA_ALPHA1_VT1_MARKER:
            run.append(w)
            if len(run) >= DFA_VT1_MIN_CONSECUTIVE_WINDOWS:
                crossing_run = run[:DFA_VT1_MIN_CONSECUTIVE_WINDOWS]
                break
        else:
            run = []
    crossing_hr = round(statistics.mean(w.mean_hr for w in crossing_run), 1) if crossing_run else None
    lowest = min(valid, key=lambda w: w.dfa_alpha1) if valid else None  # type: ignore[arg-type,return-value]

    if alpha1 is None:
        interpretation = "Not enough valid box sizes to compute a scaling exponent."
    else:
        if alpha1 >= 1.0:
            interpretation = f"Whole-activity alpha1={alpha1:.3f} - low-intensity range, well below the aerobic threshold."
        elif alpha1 >= DFA_ALPHA1_VT1_MARKER:
            interpretation = f"Whole-activity alpha1={alpha1:.3f} - approaching the aerobic threshold range."
        else:
            interpretation = f"Whole-activity alpha1={alpha1:.3f} - at or above the aerobic threshold intensity range."
        if not valid:
            interpretation += " No valid 2-minute windows, so no threshold estimate."
        elif not crossing_run:
            assert lowest is not None
            interpretation += (
                f" alpha1 did not stay below {DFA_ALPHA1_VT1_MARKER} for {DFA_VT1_MIN_CONSECUTIVE_WINDOWS} "
                f"consecutive windows in {len(valid)} valid 2-minute windows (lowest single window "
                f"{lowest.dfa_alpha1} at {lowest.mean_hr} bpm), so this session stayed below the aerobic "
                "threshold marker."
            )
        else:
            interpretation += (
                f" alpha1 first stayed below {DFA_ALPHA1_VT1_MARKER} for {DFA_VT1_MIN_CONSECUTIVE_WINDOWS} "
                f"consecutive windows at ~{crossing_hr} bpm (from {crossing_run[0].start_seconds / 60:.1f} min) "
                "- a personal starting estimate, to be confirmed across sessions."
            )
    if pct_corrected > 0:
        interpretation += f" {pct_corrected}% of beats were artifact-corrected."
    if longest_run > RR_ARTIFACT_MAX_RUN:
        interpretation += (
            f" Caution: {longest_run} consecutive beats needed correction somewhere in this activity - "
            "likely a stretch of lost strap contact; the whole-activity value includes it."
        )

    return DFAAlpha1Response(
        activity_id=resolved_id,
        activity_selector=_lookup_activity_selector(resolved_id),
        point_count=len(rr),
        pct_beats_corrected=pct_corrected,
        longest_correction_run=longest_run,
        dfa_alpha1=round(alpha1, 4) if alpha1 is not None else None,
        dfa_alpha1_uncorrected=round(alpha1_raw, 4) if alpha1_raw is not None else None,
        box_sizes_used=box_sizes,
        window_seconds=DFA_WINDOW_SECONDS,
        windows=windows,
        valid_window_count=len(valid),
        vt1_marker=DFA_ALPHA1_VT1_MARKER,
        vt1_marker_reached=bool(crossing_run),
        hr_at_first_vt1_crossing=crossing_hr,
        lowest_window_alpha1=lowest.dfa_alpha1 if lowest else None,
        lowest_window_hr=lowest.mean_hr if lowest else None,
        interpretation=interpretation,
    )


@app.get("/health")
def health():
    return {"status": "ok"}
