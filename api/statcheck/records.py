"""Single metrics, the summary, annotations and recent activity."""

import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Path, Query
from pydantic import BaseModel

import db

from . import data
from .data import (
    EXTENSION,
    HealthMetricResponse,
    MEASUREMENT_BY_METRIC,
    MetricName,
    build_health_metric_response,
    local_date,
)
from .web import app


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
    id: str  # for editing or deleting the note
    text: str
    timestamp: str
    end_date: Optional[str] = None


class AnnotationEdit(BaseModel):
    """Only the fields given are changed."""

    text: Optional[str] = None
    date: Optional[str] = None  # YYYY-MM-DD: moves the note to that day
    end_date: Optional[str] = None  # null or "" makes it a single-day note


class AnnotationsListResponse(BaseModel):
    days: int
    annotations: list[dict]


def _note_text(text: str) -> str:
    text = text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Annotation text must not be empty.")
    if len(text) > 500:
        raise HTTPException(status_code=422, detail="Annotation text too long (max 500 chars).")
    return text


def _check_note_period(start: str, end: str) -> None:
    try:
        start_day = datetime.strptime(start, "%Y-%m-%d").date()
        end_day = datetime.strptime(end, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid date or end_date - expected YYYY-MM-DD.")
    if end_day < start_day:
        raise HTTPException(status_code=422, detail=f"end_date ({end}) is before date ({start}).")


def _note_day_ns(day: str) -> int:
    """When to store a note that has a date but no time: noon local time, so
    it lands unambiguously on that calendar day regardless of tz bucketing.

    InfluxDB keeps one point per (measurement, tags, timestamp), so a second
    note at exactly noon would silently overwrite the first. A sub-second
    offset keeps them distinct and still on that day."""
    try:
        noon = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=ZoneInfo(data.LOCAL_TZ))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid date '{day}' - expected YYYY-MM-DD.")
    # Whole microseconds, the finest PostgreSQL keeps: the time is the note's id.
    return int(noon.timestamp()) * 1_000_000_000 + time.time_ns() % 1_000_000_000 // 1000 * 1000


def _ns_to_iso(ts_ns: int) -> str:
    return datetime.fromtimestamp(ts_ns // 1_000_000_000, timezone.utc).isoformat()


@app.post("/annotation", response_model=AnnotationResponse)
def create_annotation(req: AnnotationRequest):
    """Log an intervention/context annotation ("started medication X",
    "travel week", "changed sleep schedule") into the database's
    HealthAnnotations measurement (a table, on PostgreSQL). Without these
    markers, n-of-1 trend data can't separate an intervention effect from
    drift. Written to the database (not a local file) so Grafana can draw them as vertical annotation
    lines across every chart (add an annotation query on HealthAnnotations)."""
    text = _note_text(req.text)
    if req.end_date is not None:
        if req.date is None:
            raise HTTPException(status_code=422, detail="end_date needs a start date: give date as well.")
        _check_note_period(req.date, req.end_date)
    if req.date is not None:
        ts_ns = _note_day_ns(req.date)
    else:
        ts_ns = int(datetime.now(timezone.utc).timestamp() * 1_000_000) * 1000
    db.write_annotation(ts_ns, text, req.end_date)

    return AnnotationResponse(success=True, id=str(ts_ns), text=text, timestamp=_ns_to_iso(ts_ns), end_date=req.end_date)


NoteId = Path(..., pattern=r"^\d{1,19}$", description="The note's id, from /annotations")


def _stored_note(note_id: str) -> tuple[str, str, Optional[str]]:
    # 19 digits reach past InfluxDB's 64-bit times.
    note = db.get_annotation(int(note_id)) if int(note_id) < 2**63 else None
    if note is None:
        raise HTTPException(status_code=404, detail=f"No note with id {note_id}. GET /annotations lists them.")
    return note


@app.patch("/annotation/{note_id}", response_model=AnnotationResponse)
def edit_annotation(req: AnnotationEdit, note_id: str = NoteId):
    """Correct a note's text, date or end_date. Fields left out keep their
    value; an end_date of null removes it. Moving a note to another day gives
    it a new id, returned here."""
    timestamp, text, end_date = _stored_note(note_id)
    old_day = local_date(timestamp)
    if req.text is not None:
        text = _note_text(req.text)
    if "end_date" in req.model_fields_set:
        end_date = req.end_date or None
    day = old_day if req.date is None else req.date
    if end_date is not None:
        _check_note_period(day, end_date)
    ts_ns = int(note_id)
    new_ts_ns = ts_ns if day == old_day else _note_day_ns(day)
    db.update_annotation(ts_ns, new_ts_ns, text, end_date)

    return AnnotationResponse(success=True, id=str(new_ts_ns), text=text, timestamp=_ns_to_iso(new_ts_ns), end_date=end_date)


@app.delete("/annotation/{note_id}", response_model=AnnotationResponse)
def delete_annotation(note_id: str = NoteId):
    """Delete one note for good. Returns what was deleted, so a mistake can
    be logged again."""
    timestamp, text, end_date = _stored_note(note_id)
    db.delete_annotation(int(note_id))
    return AnnotationResponse(success=True, id=note_id, text=text, timestamp=timestamp, end_date=end_date)


@app.get("/annotations", response_model=AnnotationsListResponse)
def list_annotations(
    days: int = Query(30, gt=0, le=730, description="How many days back to list annotations"),
):
    """List intervention/context annotations logged in the last N days. A
    note that covers a period has end_date, its last day (inclusive); pass
    date and end_date to /health-period-comparison to see what changed."""
    annotations = [
        {
            "id": str(db.time_to_ns(time_str)),
            "timestamp": time_str,
            "date": local_date(time_str),
            "text": text,
            "end_date": end_date,
        }
        for time_str, text, end_date in db.list_annotations(timedelta(days=days))
    ]

    return AnnotationsListResponse(days=days, annotations=annotations)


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
