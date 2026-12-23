"""Garmin's rating of each part of the sleep score, for /health-sleep-night.
Runs in the same process as the R-R extractor.

garmin-grafana stores a night's overall score but not the ratings behind it
(time asleep, stages, stress, wake-ups, restlessness). This reads them with the
same read-only tokens and writes them to SleepScoreParts, one point per night
at 00:00 UTC of its date, as JSON.

Garmin is only asked about nights that garmin-grafana has already stored and
that have no ratings yet, or whose score has changed since. Every
SLEEP_PARTS_INTERVAL_MINUTES (default 30; 0 turns it off).
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException

import db
from rr_extractor import app, get_garmin_client

ZONE = ZoneInfo(os.environ.get("HEALTH_METRICS_TZ", "UTC"))
INTERVAL_MINUTES = int(os.environ.get("SLEEP_PARTS_INTERVAL_MINUTES", "30"))
LOOKBACK_DAYS = 14
MEASUREMENT = "SleepScoreParts"
# Garmin's name -> ours.
PARTS = {"totalDuration": "duration", "deepPercentage": "deep", "remPercentage": "rem",
         "lightPercentage": "light", "stress": "stress", "awakeCount": "awake", "restlessness": "restless"}

log = logging.getLogger("sleep_scores")


def tidy(sleep: dict) -> Optional[dict]:
    """The part of Garmin's answer worth keeping, or None if it has no ratings."""
    night = sleep.get("dailySleepDTO") or {}
    scores = night.get("sleepScores") or {}
    parts = [{"key": key, "rating": scores[name]["qualifierKey"].lower(), "value": scores[name].get("value"),
              "low": scores[name].get("optimalStart"), "high": scores[name].get("optimalEnd")}
             for name, key in PARTS.items() if (scores.get(name) or {}).get("qualifierKey")]
    if not parts:
        return None
    return {"rating": ((scores.get("overall") or {}).get("qualifierKey") or "").lower() or None, "parts": parts,
            "need_minutes": (night.get("sleepNeed") or {}).get("actual")}


def pending() -> dict[str, float]:
    """Night -> its stored score, for the nights to ask Garmin about."""
    since = timedelta(days=LOOKBACK_DAYS)
    nights: dict[str, float] = {}
    for r in sorted(db.select_rows("SleepSummary", ["sleepScore"], since=since), key=lambda r: r["time_ns"]):
        if r["sleepScore"] is not None:
            nights[datetime.fromtimestamp(r["time_ns"] / 1e9, tz=ZONE).date().isoformat()] = r["sleepScore"]
    done = {datetime.fromtimestamp(r["time_ns"] / 1e9, tz=timezone.utc).date().isoformat(): r["score"]
            for r in db.select_rows(MEASUREMENT, ["score"], since=since + timedelta(days=2))}
    return {day: score for day, score in nights.items() if done.get(day) != score}


def run_once() -> None:
    todo = pending()
    if not todo:
        return
    client = get_garmin_client()
    for day, score in sorted(todo.items(), reverse=True):
        found = tidy(client.get_sleep_data(day) or {})
        at = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        db.write_points(MEASUREMENT, [(at, {}, {"score": float(score), "parts": json.dumps(found) if found else ""})])
        log.info("Sleep ratings for %s: %s", day, "stored" if found else "Garmin has none")
        time.sleep(1)


def _loop() -> None:
    while True:
        try:
            run_once()
        except HTTPException as e:
            log.info("Sleep ratings: %s", e.detail)
        except Exception as e:  # the loop must outlive any one failure
            log.warning("Sleep ratings failed: %s", e)
        time.sleep(INTERVAL_MINUTES * 60)


@app.on_event("startup")
def _start() -> None:
    if INTERVAL_MINUTES > 0:
        threading.Thread(target=_loop, name="sleep-scores", daemon=True).start()
