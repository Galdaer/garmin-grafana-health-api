"""InfluxDB and PostgreSQL must give the same answers. Loads the same demo data
into a real database of each kind and compares every endpoint.

Needs api/requirements.txt, httpx2 and both databases (see the README's
Development section): python -m pytest tests_db
It writes to and deletes from the databases it is given, so it makes a new
InfluxDB database and PostgreSQL schema for each run and drops them after."""

import importlib.util
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
TZ = "America/Chicago"
INFLUX_URL = os.environ.get("INFLUXDB_URL", "http://localhost:8086")
POSTGRES = {
    "POSTGRES_HOST": os.environ.get("POSTGRES_HOST", "localhost"),
    "POSTGRES_PORT": os.environ.get("POSTGRES_PORT", "5432"),
    "POSTGRES_USER": os.environ.get("POSTGRES_USER", "garmin"),
    "POSTGRES_PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
    "POSTGRES_DATABASE": os.environ.get("POSTGRES_DATABASE", "garmin_stats"),
}


def demo_points(now):
    """The demo data as (measurement, tags, fields, epoch seconds), plus what
    it lacks: a recorded activity, and chest-strap mornings."""
    spec = importlib.util.spec_from_file_location("generate_demo_data", ROOT / "demo" / "generate_demo_data.py")
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    device = {"Device": "demo-watch"}
    demo.line = lambda measurement, fields, when: (measurement, device, fields, int(when.timestamp()))
    demo.journal_line = lambda behavior, category, status, value, day: (
        "LifestyleJournal", {**device, "behavior": behavior, "category": category},
        {"status": status, "value": float(value)},
        int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()))
    points = demo.build(TZ)

    start = int((now - timedelta(days=2)).timestamp())
    for second in range(420):
        rate = 90 + second / 4 if second < 300 else 165 - (second - 300) / 3
        points.append(("ActivityGPS", {"ActivityID": "9001", "ActivitySelector": "demo-running"},
                       {"HeartRate": float(round(rate))}, start + second))
    rng = random.Random(3)
    local_day = now.astimezone(ZoneInfo(TZ)).replace(hour=7, minute=0, second=0, microsecond=0)
    for days_ago in range(1, 9):
        first = int((local_day - timedelta(days=days_ago)).timestamp())
        for beat in range(200):
            points.append(("HRV_RR_Intervals", {"ActivityID": str(8000 + days_ago)},
                           {"RRInterval": 1.0 + rng.gauss(0, 0.04)}, first + beat))
    return points


def snapshot(points_file, **env):
    run = subprocess.run(
        [sys.executable, str(ROOT / "tests_db" / "snapshot.py"), str(points_file)],
        env={**os.environ, "HEALTH_METRICS_TZ": TZ, "HEALTH_API_KEY": "", **env}, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    """Both databases' answers. "The last 30 days" moves on by the second,
    so the two runs start together."""
    now = datetime.now(timezone.utc)
    points_file = tmp_path_factory.mktemp("demo") / "points.json"
    points_file.write_text(json.dumps({"now": now.timestamp(), "points": demo_points(now)}))
    name = f"stat_check_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(
        host=POSTGRES["POSTGRES_HOST"], port=POSTGRES["POSTGRES_PORT"], user=POSTGRES["POSTGRES_USER"],
        password=POSTGRES["POSTGRES_PASSWORD"], dbname=POSTGRES["POSTGRES_DATABASE"], autocommit=True,
    ) as conn:
        conn.execute(f"CREATE DATABASE {name}")
        try:
            yield (
                snapshot(points_file, DATABASE_BACKEND="influxdb", INFLUXDB_URL=INFLUX_URL, INFLUXDB_DB=name),
                snapshot(points_file, DATABASE_BACKEND="postgres", **{**POSTGRES, "POSTGRES_DATABASE": name}),
            )
        finally:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            requests.post(f"{INFLUX_URL}/query", data={"q": f'DROP DATABASE "{name}"'}, timeout=30)


def differences(a, b, where=""):
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        return [d for key in a if key != "generated_at"
                for d in differences(a[key], b[key], f"{where}.{key}")]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{where}[{i}]")]
    if isinstance(a, float) and isinstance(b, (int, float)) or isinstance(b, float) and isinstance(a, int):
        return [] if math.isclose(a, b, rel_tol=1e-6, abs_tol=2e-3) else [f"{where}: {a} != {b}"]
    if isinstance(a, str) and isinstance(b, str):
        # A note's sub-second part is arbitrary (see _note_day_ns), and with it
        # the end of its id.
        a, b = (re.sub(r"(T\d\d:\d\d:\d\d)\.\d+|\b(\d{10})\d{9}\b", r"\1\2", s) for s in (a, b))
    return [] if a == b else [f"{where}: {a!r} != {b!r}"]


def test_every_endpoint_agrees(answers):
    influx, postgres = answers
    assert [a["call"] for a in influx] == [a["call"] for a in postgres]
    found = {a["call"]: d for a, b in zip(influx, postgres)
             if (d := differences({"status": a["status"], "body": a["body"]}, {"status": b["status"], "body": b["body"]}))}
    assert not found, json.dumps(found, indent=1)


def test_notes_can_be_edited_and_deleted(answers):
    for backend in answers:
        changes = [(a["status"], a["body"]) for a in backend if "/annotation/{" in a["path"]]
        assert [status for status, _ in changes] == [200, 200, 422, 200, 404, 200, 404]
        listed = [a["body"]["annotations"] for a in backend if a["path"] == "/annotations"][1:4]
        texts = [[(n["text"], bool(n["end_date"])) for n in notes] for notes in listed]
        assert texts == [[("travel week", True), ("reworded café 🏖", True)], [("travel week", True), ("reworded café 🏖", False)],
                         [("travel week", True)]]
        before, after = listed[0][1], listed[1][1]
        assert after["date"] < before["date"] and after["id"] != before["id"]


def test_the_demo_data_reaches_every_analysis(answers):
    """Two databases that both answer "no data" would agree as well."""
    refused = {a["call"]: a["status"] for a in answers[0] if a["status"] >= 400}
    assert all('"nope"' in call or "bp_systolic_sitting" in call or "VO2_max_value" in call
               or "/annotation/" in call for call in refused), refused


def test_every_get_endpoint_is_compared(answers):
    spec = subprocess.run(
        [sys.executable, "-c", "import api, json; print(json.dumps(api.app.openapi()['paths']))"],
        cwd=ROOT / "api", capture_output=True, text=True, check=True).stdout
    paths = {path for path, operations in json.loads(spec).items() if "get" in operations}
    # The PDF needs a Gotenberg server; its text is /health-data-summary.
    assert paths - {a["path"] for a in answers[0]} == {"/health-data-summary-pdf"}
