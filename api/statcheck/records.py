"""Single metrics, the summary, annotations and recent activity."""

import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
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
            local_noon = datetime.strptime(req.date, "%Y-%m-%d").replace(hour=12, tzinfo=ZoneInfo(data.LOCAL_TZ))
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
