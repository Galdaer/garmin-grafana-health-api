"""Fill one database with demo data, call every endpoint and print the answers
as JSON. test_backends.py runs this once per database and compares the two.

A process of its own per database, because db.py picks its backend from
DATABASE_BACKEND when it is imported.

Usage: python tests_db/snapshot.py <points.json>"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
import db  # noqa: E402

METRICS = ["restingHeartRate", "sleepScore", "avgOvernightHrv", "totalSteps", "VO2_max_value", "bp_systolic_sitting"]


def load(points):
    if db.DATABASE_BACKEND == "influxdb":
        requests.post(f"{db.INFLUXDB_URL}/query", data={"q": f'CREATE DATABASE "{db.INFLUXDB_DB}"'}, timeout=30).raise_for_status()
    by_measurement = {}
    for measurement, tags, fields, seconds in points:
        by_measurement.setdefault(measurement, []).append((seconds * 1_000_000_000, tags, fields))
    for measurement, rows in by_measurement.items():
        for i in range(0, len(rows), 5000):
            db.write_points(measurement, rows[i:i + 5000])


def calls(now):
    """(method, path, query parameters, JSON body), in order."""
    day = lambda n: (now - timedelta(days=n)).date().isoformat()  # noqa: E731
    at = lambda n, minutes: (now.replace(microsecond=0) - timedelta(days=n, minutes=-minutes)).isoformat()  # noqa: E731
    reading = lambda posture, systolic, diastolic, pulse, when: (  # noqa: E731
        "POST", "/heart-vitals", None,
        {"posture": posture, "systolic": systolic, "diastolic": diastolic, "pulse": pulse, "timestamp": when})

    yield "GET", "/heart-vitals-history", {"days": 30}, None  # before its table exists
    yield "GET", "/annotations", {"days": 30}, None
    yield reading("sitting", 121, 79, 60, at(9, 0))
    yield reading("sitting", 124, 80, 62, at(3, 0))
    yield reading("standing", 101, 72, 95, at(3, 4))
    yield reading("sitting", 118, 76, 58, at(1, 0))
    yield reading("standing", 116, 77, 66, at(1, 5))
    yield "POST", "/annotation", None, {"text": 'a "quoted", awkward = note\\', "date": day(5)}
    yield "POST", "/annotation", None, {"text": "travel week", "date": day(24), "end_date": day(18)}

    # {quoted} is the id of the first note above, {moved} the one an edit last returned.
    yield "PATCH", "/annotation/{quoted}", None, {"text": "reworded café 🏖"}
    yield "PATCH", "/annotation/{quoted}", None, {"end_date": day(3)}
    yield "PATCH", "/annotation/{quoted}", None, {"date": day(1)}  # after its end_date
    yield "GET", "/annotations", None, None
    yield "PATCH", "/annotation/{quoted}", None, {"date": day(6), "end_date": None}  # moves it
    yield "GET", "/annotations", None, None
    yield "DELETE", "/annotation/{quoted}", None, None  # its old id
    yield "DELETE", "/annotation/{moved}", None, None
    yield "DELETE", "/annotation/{moved}", None, None
    yield "PATCH", "/annotation/9999999999999999999", None, {"text": "x"}
    yield "GET", "/annotations", None, None

    for path in ("/health", "/health-metrics/available", "/health-summary", "/health-readiness", "/health-drift",
                 "/health-baseline-deviation", "/health-lifestyle-effects", "/health-sleep-regularity",
                 "/health-circadian-rhythm", "/health-body-battery-cycle", "/health-body-battery-now",
                 "/health-sleep-night", "/health-calories-burned", "/health-was-active-recently",
                 "/health-heart-rate-recovery", "/health-morning-hrv", "/health-sample-entropy", "/health-dfa-alpha1",
                 "/heart-vitals-history", "/annotations", "/health-data-summary"):
        yield "GET", path, None, None
    for metric in METRICS:
        yield "GET", "/health-metric", {"metric": metric, "days": 60}, None
        yield "GET", "/health-outliers", {"metric": metric, "days": 60}, None
        yield "GET", "/health-weekend-pattern", {"metric": metric, "days": 60}, None
        yield "GET", "/health-threshold-count", {"metric": metric, "threshold": 60, "days": 60}, None
        for period in (7, 28):
            yield "GET", "/health-trend", {"metric": metric, "period_days": period}, None
    yield "GET", "/health-trend", {"metric": "restingHeartRate"}, None  # the default period
    yield "GET", "/health-correlation", {"metric_a": "totalSteps", "metric_b": "sleepScore", "days": 60, "max_lag_days": 3}, None
    yield "GET", "/health-active-rest-comparison", {"outcome_metric": "sleepScore", "days": 60}, None
    yield "GET", "/health-period-comparison", {"start_date": day(24), "end_date": day(18)}, None
    yield "GET", "/health-heart-rate-recovery", {"activity_id": "9001"}, None
    yield "GET", "/health-heart-rate-recovery", {"activity_id": "nope"}, None

    goal = {"kind": "lose", "rate_pct_per_week": 0.5, "sex": "male", "birth_year": 1988, "height": 180}
    yield "POST", "/health-weight-goal", None, goal  # with Garmin's own weigh-ins
    yield "POST", "/health-weight-goal", None, {**goal, "food_days": [{"date": day(i), "kcal": 2200 + i % 3 * 100} for i in range(1, 41)]}

    yield "DELETE", "/heart-vitals/last", {"posture": "standing"}, None
    yield "GET", "/heart-vitals-history", {"days": 30}, None
    yield "DELETE", "/heart-vitals/last-pair", None, None
    yield "DELETE", "/heart-vitals/last-pair", None, None
    yield "GET", "/heart-vitals-history", {"days": 30}, None


def main():
    with open(sys.argv[1]) as f:
        data = json.load(f)
    load(data["points"])
    client = TestClient(api.app)
    answers = []
    ids = {}
    for method, path, params, body in calls(datetime.fromtimestamp(data["now"], timezone.utc)):
        url = path.format(**ids)
        response = client.request(method, url, params=params, json=body)
        is_json = response.headers["content-type"].startswith("application/json")
        answers.append({
            "call": f"{method} {path} {json.dumps(params or body or {})}",
            "path": path,
            "status": response.status_code,
            "body": response.json() if is_json else response.text,
        })
        if path.startswith("/annotation") and method in ("POST", "PATCH") and response.status_code == 200:
            name = {"POST": "travel" if body and body.get("text") == "travel week" else "quoted", "PATCH": "moved"}[method]
            ids[name] = response.json()["id"]
    json.dump(answers, sys.stdout)


if __name__ == "__main__":
    main()
