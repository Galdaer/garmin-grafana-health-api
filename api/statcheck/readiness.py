"""How today compares with your own baseline: readiness and sustained resting
heart rate deviation."""

import math
import statistics
from datetime import datetime, timedelta
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel

import db

from . import beats, data
from .data import DailyPoint, MEASUREMENT_BY_METRIC, PARTIAL_TODAY_METRICS
from .web import app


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
# How far from your own average a day must be to get a label. One SD is the
# published rule for acting on a single morning: Kiviniemi et al. (2007)
# trained easy when HRV fell below the recent mean minus one SD. The 0.5 SD
# used for averages of many days labels about half of all days.
READINESS_LABEL_SD = 1.0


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
    points = data.query_daily(metric, MEASUREMENT_BY_METRIC[metric], days)
    baseline = _gapped_baseline(points, recent_dates[0])
    check_dates = set(recent_dates)
    if metric in PARTIAL_TODAY_METRICS:
        # today's running total is partial - see PARTIAL_TODAY_METRICS
        check_dates.discard(str(datetime.now(ZoneInfo(data.LOCAL_TZ)).date()))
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
    points = data.query_daily("restingHeartRate", measurement, total_days_needed)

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
    weight 1 (hrv_source says which). readiness_z_score <= -1 =
    possible_incomplete_recovery, >= +1 = well_recovered, else typical (most
    days). One day says little: check whether the next days agree.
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
        points_by_metric[metric] = data.query_daily(metric, MEASUREMENT_BY_METRIC[metric], READINESS_BASELINE_DAYS + 1)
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
        morning = [r for r in beats.collect_morning_hrv(READINESS_BASELINE_DAYS + 1) if r.ln_rmssd is not None]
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

    if readiness_z <= -READINESS_LABEL_SD:
        interpretation: Literal["well_recovered", "typical", "possible_incomplete_recovery"] = "possible_incomplete_recovery"
    elif readiness_z >= READINESS_LABEL_SD:
        interpretation = "well_recovered"
    else:
        interpretation = "typical"

    today = datetime.now(ZoneInfo(data.LOCAL_TZ)).date()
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
