"""Heart rate recovery and everything computed from beat-to-beat (R-R)
intervals: morning HRV, Sample Entropy and DFA alpha1."""

import math
import statistics
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import BaseModel

import db

from . import data
from .data import RR_MEASUREMENT
from .web import app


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
        activity_date=peak_time.astimezone(ZoneInfo(data.LOCAL_TZ)).date().isoformat(),
        peak_hr=peak_hr,
        recovery_hr=recovery_hr,
        hr_drop=hr_drop,
        seconds_of_recovery_captured=round(seconds_captured, 0),
        is_full_60s_window=is_full_60s,
        interpretation=interpretation,
    )


# ---------------------------------------------------------------------------
# Chest-strap HRV (needs rr_extractor.py)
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
MORNING_HRV_END_SECONDS = 10  # and the last seconds, when reaching for the watch disturbs the strap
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


# Finding wrong beats at rest. Breathing alone swings a relaxed heart's
# intervals by more than 10%, so correct_rr_artifacts below, whose limit was
# chosen for exercise, threw out clean recordings with a high HRV. Lipponen &
# Tarvainen (J Med Eng Technol 2019) scale the limit to how much this
# recording varies from beat to beat, and look at the pattern: a missed, extra
# or early beat makes a jump that turns straight back. Their constants, as
# also used in NeuroKit2. In simulated readings with an RMSSD of 70-130 ms and
# no wrong beats, the old rule kept none and this one at least 98%.
BEAT_ALPHA, BEAT_C1, BEAT_C2 = 5.2, 0.13, 0.17
BEAT_WINDOW, BEAT_MEDIAN_WINDOW = 91, 11
# Not theirs: with many wrong beats the limits stretch to fit them, so a beat
# this far from its neighbours always counts as wrong.
BEAT_IMPOSSIBLE = 0.35


def _around(values: list[float], i: int, window: int) -> list[float]:
    return values[max(0, i - window // 2):i + window // 2 + 1]


def _scaled(values: list[float]) -> list[float]:
    """Each value over its limit: alpha x the quartile deviation nearby."""
    size = [abs(v) for v in values]
    out = []
    for i, v in enumerate(values):
        near = _around(size, i, BEAT_WINDOW)
        q1, _, q3 = statistics.quantiles(near, n=4, method="inclusive") if len(near) > 1 else (0.0, 0.0, 0.0)
        limit = BEAT_ALPHA * (q3 - q1) / 2
        out.append(v / limit if limit else 0.0)
    return out


def find_wrong_beats(rr: list[float]) -> list[bool]:
    """Which intervals of a resting recording aren't real heartbeats."""
    n = len(rr)
    if n < 3:
        return [False] * n
    steps = [b - a for a, b in zip(rr, rr[1:])]
    d = _scaled([statistics.fmean(steps)] + steps)
    medians = [statistics.median(_around(rr, i, BEAT_MEDIAN_WINDOW)) for i in range(n)]
    off = _scaled([(v - m) * (2 if v < m else 1) for v, m in zip(rr, medians)])
    padded = [0.0] + d + [0.0, 0.0]
    wrong = []
    for i, x in enumerate(d):
        before, after, later = padded[i], padded[i + 2], padded[i + 3]
        if x < 0:  # the same tests, mirrored
            x, before, after, later = -x, -before, -after, -later
        early = x > 1 and max(before, after) < -BEAT_C1 * x - BEAT_C2
        turns_back = x > 1 and min(after, later) < -1
        impossible = abs(rr[i] - medians[i]) > BEAT_IMPOSSIBLE * medians[i]
        wrong.append(early or turns_back or abs(off[i]) > 3 or impossible)
    return wrong


def compute_morning_rmssd(rr: list[float]) -> tuple[Optional[float], float, float, Optional[str]]:
    """RMSSD (ms) of a seated recording without its first minute and last few
    seconds, leaving out every difference that touches a wrong beat. Returns
    (rmssd_ms or None, analysed seconds, pct wrong, skip reason)."""
    end = sum(rr) - MORNING_HRV_END_SECONDS
    t = 0.0
    seg = []
    for v in rr:
        if t >= MORNING_HRV_STABILISE_SECONDS and t + v <= end:
            seg.append(v)
        t += v
    wrong = find_wrong_beats(seg)
    analysed = sum(seg)
    pct = round(100 * sum(wrong) / len(wrong), 2) if wrong else 0.0
    if analysed < MORNING_HRV_MIN_ANALYSED_SECONDS or len(seg) < 3:
        return None, analysed, pct, (
            f"only {analysed:.0f} s left without the first minute and last {MORNING_HRV_END_SECONDS} s "
            f"(< {MORNING_HRV_MIN_ANALYSED_SECONDS} s)")
    if pct > MORNING_HRV_MAX_PCT_CORRECTED:
        return None, analysed, pct, f"{pct}% of beats misread (> {MORNING_HRV_MAX_PCT_CORRECTED}%)"
    diffs = [(b - a) * 1000 for a, b, x, y in zip(seg, seg[1:], wrong, wrong[1:]) if not (x or y)]
    return math.sqrt(sum(d * d for d in diffs) / len(diffs)), analysed, pct, None


def collect_morning_hrv(days: int) -> list[MorningHrvReading]:
    tz = ZoneInfo(data.LOCAL_TZ)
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
    settles, and the last 10 seconds. Misread beats are found with Lipponen &
    Tarvainen's (2019) method and left out; the recording is skipped if they
    are > 5%. Reports RMSSD (ms) and lnRMSSD per day over the last
    `days` days, plus the 7-day mean and 7-day CV (SD/mean x 100) of
    lnRMSSD - only when there are >= 3 readings in the last 7 days
    (weekly_sufficient; Plews et al. 2014 found ~3 a week enough). Missing
    days are normal and not an error."""
    readings = collect_morning_hrv(days)
    valid = [r for r in readings if r.ln_rmssd is not None]
    cutoff = (datetime.now(ZoneInfo(data.LOCAL_TZ)).date() - timedelta(days=6)).isoformat()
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
# neither endpoint filtered them before (morning HRV has its own rule, above). Correction happens at READ time so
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
