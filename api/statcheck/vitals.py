"""Blood pressure: logging, history, orthostatic checks and deleting."""

from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import HTTPException, Query
from pydantic import BaseModel

import db

from .data import BP_MEASUREMENT
from .web import app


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
