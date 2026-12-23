"""Sleep timing and last night's detail, the daily activity rhythm and Body
Battery."""

import json
import statistics
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import BaseModel

import db

from . import data
from .web import app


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
    local_dt = dt_utc.astimezone(ZoneInfo(data.LOCAL_TZ))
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
    local_tz = ZoneInfo(data.LOCAL_TZ)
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


class BodyBatteryNowResponse(BaseModel):
    value: float
    at: str  # local time of the reading


@app.get("/health-body-battery-now", response_model=BodyBatteryNowResponse)
def get_health_body_battery_now():
    """The newest synced Body Battery reading and when it was taken. The daily
    metrics hold the level at waking and the day's high and low, never the
    current one. As fresh as the watch's last sync; 404s after 2 days."""
    points = db.series("BodyBatteryIntraday", "BodyBatteryLevel", since=timedelta(days=2), descending=True, limit=1)
    if not points:
        raise HTTPException(status_code=404, detail="No Body Battery readings in the last 2 days.")
    at, level = points[0]
    return BodyBatteryNowResponse(value=level, at=at.astimezone(ZoneInfo(data.LOCAL_TZ)).isoformat())


SLEEP_STAGES = {0: "deep", 1: "light", 2: "rem", 3: "awake"}
SLEEP_NIGHT_FIELDS = ["sleepScore", "sleepTimeSeconds", "deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds"]
# Asked for one by one: on PostgreSQL a column garmin-grafana never had a
# value for doesn't exist, and naming it would empty the whole answer.
SLEEP_NIGHT_OPTIONAL_FIELDS = ["awakeSleepSeconds", "awakeCount", "restlessMomentsCount", "avgSleepStress"]


class SleepStage(BaseModel):
    at: str
    stage: str  # deep, light, rem or awake
    seconds: float


class SleepNightResponse(BaseModel):
    date: str  # local date of waking
    start: str
    end: str
    sleepScore: float
    sleepTimeSeconds: Optional[float] = None
    deepSleepSeconds: Optional[float] = None
    lightSleepSeconds: Optional[float] = None
    remSleepSeconds: Optional[float] = None
    awakeSleepSeconds: Optional[float] = None
    awakeCount: Optional[float] = None
    restlessMomentsCount: Optional[float] = None
    avgSleepStress: Optional[float] = None
    stages: list[SleepStage]
    garmin: Optional[dict] = None  # {"rating", "parts": [{"key", "rating", "value", "low", "high"}], "need_minutes"}


@app.get("/health-sleep-night", response_model=SleepNightResponse)
def get_health_sleep_night():
    """The latest night in detail: its score, time in each stage, the stages in
    order, and in `garmin` Garmin's own rating of each part of the score with
    its ideal range, and the sleep Garmin says was needed. `garmin` is null
    unless the optional extractor (sleep_scores.py) has stored the ratings.
    Wrist-sensor sleep stages are estimates. 404s without a scored night in
    the last 3 days."""
    rows = [r for r in db.select_rows("SleepSummary", SLEEP_NIGHT_FIELDS, since=timedelta(days=3))
            if r["sleepScore"] is not None]
    if not rows:
        raise HTTPException(status_code=404, detail="No sleep recorded in the last 3 days.")
    # A night can have several rows, each more complete than the one before.
    row = max(rows, key=lambda r: r["time_ns"])
    for name in SLEEP_NIGHT_OPTIONAL_FIELDS:
        found = db.select_rows("SleepSummary", [name], start_ns=row["time_ns"], end_ns=row["time_ns"])
        row[name] = next((r[name] for r in found if r[name] is not None), None)
    zone = ZoneInfo(data.LOCAL_TZ)
    end = datetime.fromtimestamp(row["time_ns"] / 1e9, tz=timezone.utc)
    start = end - timedelta(seconds=(row["sleepTimeSeconds"] or 0) + (row["awakeSleepSeconds"] or 0))
    day = end.astimezone(zone).date().isoformat()
    stages = db.select_rows("SleepIntraday", ["SleepStageLevel", "SleepStageSeconds"],
                            start_ns=int((start.timestamp() - 120) * 1e9), end_ns=row["time_ns"])
    midnight = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()) * 1_000_000_000
    parts = [p["parts"] for p in db.select_rows("SleepScoreParts", ["parts"], start_ns=midnight, end_ns=midnight)
             if p["parts"]]
    return SleepNightResponse(
        date=day, start=start.astimezone(zone).isoformat(), end=end.astimezone(zone).isoformat(),
        **{name: row[name] for name in SLEEP_NIGHT_FIELDS + SLEEP_NIGHT_OPTIONAL_FIELDS},
        stages=[SleepStage(at=datetime.fromtimestamp(s["time_ns"] / 1e9, tz=timezone.utc).astimezone(zone).isoformat(),
                           stage=SLEEP_STAGES[int(s["SleepStageLevel"])], seconds=s["SleepStageSeconds"])
                for s in stages if s["SleepStageSeconds"] and s["SleepStageLevel"] in SLEEP_STAGES],
        garmin=json.loads(parts[-1]) if parts else None,
    )
