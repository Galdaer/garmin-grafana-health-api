"""Settings, the list of metrics, daily values from the database, and the data
quality checks the endpoints share."""

import importlib
import os
from datetime import date, datetime, timedelta
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel

import db

LOCAL_TZ = os.environ.get("HEALTH_METRICS_TZ", "UTC")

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

# Used in the endpoint signatures so FastAPI/Pydantic validates the
# metric name and documents it as an enum in the generated OpenAPI schema,
# instead of a manual `if metric not in ...` check with a plain str type.
MetricName = Literal[tuple(MEASUREMENT_BY_METRIC.keys())]  # type: ignore[valid-type]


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
RUNNING_TOTAL_METRICS = {"totalSteps", "totalDistanceMeters", "activeKilocalories"}

# Not totals, but not final until midnight either. restStressPercentage is
# the share of the day so far spent at rest (higher is calmer): just after
# midnight it is near 100%, against a usual 10-50% for a full day.
PARTIAL_TODAY_METRICS = RUNNING_TOTAL_METRICS | {"restStressPercentage", "bodyBatteryLowestValue"}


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
