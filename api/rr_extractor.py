"""
R-R interval extractor: an optional second service for the chest-strap
endpoints (/health-morning-hrv, /health-sample-entropy, /health-dfa-alpha1
and the chest-strap path of /health-readiness).

garmin-grafana stores an activity's smoothed 1 Hz heart rate (the FIT file's
`record` messages) but not its `hrv` messages. Those carry real beat-to-beat
R-R intervals, recorded only when an ECG chest strap such as the Garmin
HRM-200 was the heart-rate source. This service downloads each new
activity's original FIT file with garmin-grafana's own Garmin Connect
tokens, reads the `hrv` messages and writes the intervals to the
HRV_RR_Intervals measurement (a table, on PostgreSQL), tagged with the
activity's ActivityID and ActivitySelector.

`hrv` messages carry no timestamp of their own. Each interval's time is the
first `record` message's timestamp plus the running sum of the intervals
before it (accurate to about 2 seconds over a 30-minute activity).

Garmin Connect tokens are read from TOKEN_DIR and never written: garmin-grafana
owns that file. If the access token is about to expire, a run is skipped
rather than refreshed, because a refresh here can't be saved and could leave
garmin-grafana holding an outdated refresh token. garmin-grafana refreshes
the file on its next fetch and the following run goes ahead.

Every RR_EXTRACT_INTERVAL_MINUTES (default 30; 0 turns the schedule off) it
looks at the activities of the last RR_EXTRACT_LOOKBACK_DAYS days. Each is
downloaded once: an activity without R-R data (any wrist-only recording) is
recorded in HRV_RR_Checked and not downloaded again. A failed download is
retried after RR_EXTRACT_RETRY_HOURS.

Endpoints:
  POST /extract-rr/{activity_id}  extract one activity now (422 if it has no R-R data)
  GET  /rr-intervals              the stored series for an activity (default: the latest)
  GET  /pending-activities        the activities the next run would download
  GET  /health
"""

import io
import json
import logging
import os
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

import db

TOKEN_DIR = os.environ.get("TOKEN_DIR", "/tokens")
EXTRACT_INTERVAL_MINUTES = int(os.environ.get("RR_EXTRACT_INTERVAL_MINUTES", "30"))
LOOKBACK_DAYS = int(os.environ.get("RR_EXTRACT_LOOKBACK_DAYS", "7"))
RETRY_HOURS = int(os.environ.get("RR_EXTRACT_RETRY_HOURS", "6"))

RR_MEASUREMENT = "HRV_RR_Intervals"
CHECKED_MEASUREMENT = "HRV_RR_Checked"
# garminconnect refreshes a token that expires within 15 minutes; staying
# clear of that window means this service never triggers a refresh.
TOKEN_MIN_REMAINING_SECONDS = 20 * 60

log = logging.getLogger("rr_extractor")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(
    title="Garmin R-R Interval Extractor",
    version="0.2.0",
    description=(
        "Extracts beat-to-beat R-R intervals from chest-strap Garmin activities' FIT files "
        "into the garmin-grafana database, for the health API's HRV endpoints."
    ),
)


# ---------------------------------------------------------------------------
# Garmin Connect
# ---------------------------------------------------------------------------


def _token_file() -> Path:
    path = Path(TOKEN_DIR).expanduser()
    return path if path.suffix == ".json" else path / "garmin_tokens.json"


def _seconds_until_expiry(tokens: dict) -> Optional[float]:
    """Seconds left on the access token (a JWT), or None if unreadable."""
    import base64

    token = tokens.get("di_token")
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"]) - time.time()
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def get_garmin_client():
    """Logs in with garmin-grafana's saved tokens, passed as text rather
    than a path so garminconnect has nowhere to write them back."""
    try:
        raw = _token_file().read_text()
        tokens = json.loads(raw)
    except (OSError, ValueError) as e:
        raise HTTPException(
            status_code=502,
            detail=f"Can't read garmin-grafana's Garmin Connect tokens at {_token_file()}: {e}",
        )
    remaining = _seconds_until_expiry(tokens)
    if remaining is not None and remaining < TOKEN_MIN_REMAINING_SECONDS:
        raise HTTPException(
            status_code=503,
            detail=(
                "garmin-grafana's Garmin Connect token expires within "
                f"{TOKEN_MIN_REMAINING_SECONDS // 60} minutes. Not refreshing it here (the new token "
                "couldn't be saved for garmin-grafana); it refreshes on its next fetch. Try again later."
            ),
        )
    import garminconnect

    client = garminconnect.Garmin()
    try:
        client.login(raw)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Garmin Connect login failed: {e}")
    return client


def download_and_parse_fit(client, activity_id: int):
    from fitparse import FitFile

    try:
        zip_data = client.download_activity(str(activity_id), dl_fmt=client.ActivityDownloadFormat.ORIGINAL)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to download activity {activity_id}: {e}")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_data)) as zip_ref:
            fit_filename = next((f for f in zip_ref.namelist() if f.lower().endswith(".fit")), None)
            if fit_filename is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Activity {activity_id}'s downloaded archive contains no .fit file to parse.",
                )
            fit_data = zip_ref.read(fit_filename)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=502, detail=f"Activity {activity_id}'s download was not a valid zip archive.")
    fitfile = FitFile(io.BytesIO(fit_data))
    fitfile.parse()
    return fitfile


def extract_rr_series_with_timestamps(fitfile) -> tuple[list[float], list[datetime]]:
    """(R-R intervals in seconds, each beat's UTC time). The activity start
    is the first `record` message's timestamp; each interval is the time to
    the next beat, so the beat times are its running sum."""
    records = [m.get_values() for m in fitfile.get_messages("record")]
    if not records or records[0].get("timestamp") is None:
        raise HTTPException(
            status_code=502,
            detail="Activity's FIT file has no record messages with a timestamp - cannot anchor R-R timestamps.",
        )
    activity_start = records[0]["timestamp"]
    if activity_start.tzinfo is None:
        activity_start = activity_start.replace(tzinfo=timezone.utc)

    # Each hrv message packs up to 5 intervals; unused slots are None. A
    # zero-length interval is a sensor dropout, not a beat: kept, it would
    # share the previous beat's timestamp and overwrite that real interval.
    rr_series = [
        v
        for msg in fitfile.get_messages("hrv")
        for v in (msg.get_values().get("time") or ())
        if v is not None and v > 0
    ]
    timestamps = []
    running_offset = 0.0
    for rr in rr_series:
        running_offset += rr
        timestamps.append(activity_start + timedelta(seconds=running_offset))
    return rr_series, timestamps


def lookup_activity_selector(activity_id: int) -> Optional[str]:
    """garmin-grafana's readable ActivitySelector tag (e.g.
    "20260713T003933UTC-walking"), which its Grafana activity picker is
    built from. Written as a tag on the R-R points too, so R-R panels can
    use the same picker."""
    try:
        values = db.distinct_tag_values(["ActivityGPS"], "ActivitySelector", tags={"ActivityID": str(activity_id)})
    except db.DatabaseError:
        return None
    return values[0] if values else None


def _mark_checked(activity_id: int, result: str) -> None:
    """Best effort: a failure here is logged, never raised, so it can't hide
    the error that is being recorded."""
    try:
        db.write_points(CHECKED_MEASUREMENT, [(time.time_ns(), {"ActivityID": str(activity_id)}, {"result": result})])
    except db.DatabaseError as e:
        log.warning("Couldn't record activity %s as checked: %s", activity_id, e)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


class ExtractRRResponse(BaseModel):
    activity_id: int
    rr_interval_count: int
    duration_seconds: float
    mean_rr_seconds: float
    implied_mean_hr_bpm: float


@app.post("/extract-rr/{activity_id}", response_model=ExtractRRResponse)
def extract_rr(activity_id: int):
    """Downloads one activity's FIT file and writes its R-R intervals.
    422 (not an empty success) when the activity has none, which is the
    normal case for a wrist-only recording; it is then recorded as checked
    and not downloaded again by the schedule."""
    client = get_garmin_client()
    try:
        fitfile = download_and_parse_fit(client, activity_id)
        rr_series, timestamps = extract_rr_series_with_timestamps(fitfile)
    except HTTPException as e:
        _mark_checked(activity_id, "no_hrv_data" if e.status_code == 422 else "error")
        raise

    if not rr_series:
        _mark_checked(activity_id, "no_hrv_data")
        raise HTTPException(
            status_code=422,
            detail=(
                f"Activity {activity_id} has no hrv R-R interval data - this is expected for "
                "wrist-only recordings (no ECG chest strap, e.g. Garmin HRM-200, was the "
                "recording source). Not an error."
            ),
        )

    tags = {"ActivityID": str(activity_id)}
    selector = lookup_activity_selector(activity_id)
    if selector:
        tags["ActivitySelector"] = selector
    # One batched write: a 30-minute activity is about 3,500 intervals.
    db.write_points(
        RR_MEASUREMENT,
        [
            (int(ts.timestamp() * 1_000_000_000), tags, {"RRInterval": float(rr)})
            for rr, ts in zip(rr_series, timestamps)
        ],
    )

    mean_rr = sum(rr_series) / len(rr_series)
    return ExtractRRResponse(
        activity_id=activity_id,
        rr_interval_count=len(rr_series),
        duration_seconds=round(sum(rr_series), 3),
        mean_rr_seconds=round(mean_rr, 4),
        implied_mean_hr_bpm=round(60.0 / mean_rr, 2) if mean_rr > 0 else 0.0,
    )


class RRPoint(BaseModel):
    time: str
    rr_interval: float


class RRIntervalsResponse(BaseModel):
    activity_id: int
    point_count: int
    mean_rr_seconds: float
    duration_seconds: float
    points: list[RRPoint]


def _rfc3339_ns(time_ns: int) -> str:
    """The time format InfluxDB returns: UTC, up to nine fractional digits,
    trailing zeros dropped."""
    seconds, fraction = divmod(int(time_ns), 1_000_000_000)
    text = datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    digits = f"{fraction:09d}".rstrip("0")
    return f"{text}.{digits}Z" if digits else f"{text}Z"


@app.get("/rr-intervals", response_model=RRIntervalsResponse)
def get_rr_intervals(
    activity_id: Optional[int] = Query(
        None, description="Garmin Activity ID; defaults to the most recent activity with R-R data"
    ),
):
    """The stored R-R series for an activity, or for the most recent
    activity with R-R data. 404 if there is none."""
    resolved = activity_id
    if resolved is None:
        latest = db.latest_tag_value(RR_MEASUREMENT, "RRInterval", "ActivityID")
        if latest is None:
            raise HTTPException(status_code=404, detail="No R-R interval data exists for any activity yet.")
        resolved = int(latest)
    rows = db.select_rows(RR_MEASUREMENT, ["RRInterval"], tags={"ActivityID": str(resolved)})
    points = [RRPoint(time=_rfc3339_ns(r["time_ns"]), rr_interval=round(r["RRInterval"], 4)) for r in rows
              if r["RRInterval"] is not None]
    if not points:
        raise HTTPException(status_code=404, detail=f"No R-R interval data found for activity {resolved}.")
    rr_values = [p.rr_interval for p in points]
    return RRIntervalsResponse(
        activity_id=resolved,
        point_count=len(points),
        mean_rr_seconds=round(sum(rr_values) / len(rr_values), 4),
        duration_seconds=round(sum(rr_values), 3),
        points=points,
    )


class PendingActivitiesResponse(BaseModel):
    lookback_days: int
    pending_activity_ids: list[int]


def pending_activity_ids() -> list[int]:
    """Activities from the last LOOKBACK_DAYS days that have no R-R data
    yet and weren't already found to have none. One whose download failed
    waits RETRY_HOURS before it's tried again."""
    since = timedelta(days=LOOKBACK_DAYS)
    # ActivitySummary as well as ActivityGPS: a short indoor recording (a
    # seated morning HRV reading) may have no GPS points at all.
    all_ids = set(db.distinct_tag_values(["ActivityGPS", "ActivitySummary"], "ActivityID", since=since))
    done = set(db.distinct_tag_values([RR_MEASUREMENT], "ActivityID", since=since + timedelta(days=1)))
    retry_after = time.time_ns() - RETRY_HOURS * 3600 * 1_000_000_000
    for row in db.select_rows(CHECKED_MEASUREMENT, ["ActivityID", "result"], since=since + timedelta(days=1)):
        if row["result"] == "no_hrv_data" or row["time_ns"] > retry_after:
            done.add(row["ActivityID"])
    return sorted(int(a) for a in all_ids - done if a and a.isdigit())


@app.get("/pending-activities", response_model=PendingActivitiesResponse)
def get_pending_activities():
    """The activity IDs the next scheduled run would download."""
    return PendingActivitiesResponse(lookback_days=LOOKBACK_DAYS, pending_activity_ids=pending_activity_ids())


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


def run_once() -> None:
    try:
        pending = pending_activity_ids()
    except db.DatabaseError as e:
        log.warning("Can't list pending activities: %s", e)
        return
    for activity_id in pending:
        try:
            result = extract_rr(activity_id)
            log.info("Activity %s: %s R-R intervals written", activity_id, result.rr_interval_count)
        except HTTPException as e:
            if e.status_code == 503:  # token about to expire: try the whole batch next run
                log.info("%s", e.detail)
                return
            if e.status_code == 422:
                log.info("Activity %s: no R-R data (wrist-only recording)", activity_id)
            else:
                log.warning("Activity %s: %s", activity_id, e.detail)
        except db.DatabaseError as e:
            log.warning("Activity %s: %s", activity_id, e)


def _schedule_loop() -> None:
    while True:
        run_once()
        time.sleep(EXTRACT_INTERVAL_MINUTES * 60)


@app.on_event("startup")
def _start_schedule() -> None:
    # A background thread, so a slow first run never delays the health check.
    if EXTRACT_INTERVAL_MINUTES > 0:
        threading.Thread(target=_schedule_loop, name="rr-schedule", daemon=True).start()
        log.info("Checking for new chest-strap activities every %s minutes", EXTRACT_INTERVAL_MINUTES)
    else:
        log.info("Schedule off (RR_EXTRACT_INTERVAL_MINUTES=0): extraction only through POST /extract-rr")
