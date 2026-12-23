"""The app as it really runs: FastAPI routing, validation, response models and
the OpenAPI spec the MCP server builds its tools from. The unit tests in
tests/ stub all of that out, so this needs api/requirements.txt and runs on
its own: python -m pytest tests_http
Only the database is faked."""

import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
import api  # noqa: E402

NOW = datetime.now(timezone.utc)
SPEC = api.app.openapi()
GET_PATHS = [path for path, operations in SPEC["paths"].items() if "get" in operations]
# Values for the parameters that have no default.
REQUIRED = {
    "metric": "restingHeartRate",
    "metric_a": "sleepScore",
    "metric_b": "avgOvernightHrv",
    "outcome_metric": "sleepScore",
    "threshold": 50,
    "start_date": (NOW - timedelta(days=12)).date().isoformat(),
    "days": 30,
}


def _required_params(path):
    parameters = SPEC["paths"][path]["get"].get("parameters", [])
    return {p["name"]: REQUIRED[p["name"]] for p in parameters if p["required"]}


def _daily_mean(measurement, field, days, offset_days, bucket_tz, tags=None):
    rng = random.Random(field)
    today = NOW.date()
    status = field == "status"
    return [
        ((today - timedelta(days=i)).isoformat(), float(i % 2) if status else rng.uniform(45, 60))
        for i in range(min(days, 100) - 1, -1, -1)
    ]


def _series(measurement, field, since=None, min_value=None, tag=None, descending=False, limit=None):
    if measurement == api.RR_MEASUREMENT:
        rng = random.Random(1)
        points = [(NOW - timedelta(seconds=600 - i), 0.9 + rng.gauss(0, 0.03)) for i in range(600)]
    elif field == "HeartRate":
        points = [(NOW - timedelta(seconds=300 - i), 150.0 - max(0, i - 200) / 3) for i in range(300)]
    else:
        points = [
            (NOW - timedelta(minutes=15 * i), 50 + 40 * math.sin(i / 15)) for i in range(4 * 24 * 10, -1, -1)
        ]
    points = [(t, v) for t, v in points if min_value is None or v >= min_value]
    if descending:
        points.reverse()
    return points[:limit]


@pytest.fixture
def written():
    return []


@pytest.fixture
def client(monkeypatch, written):
    fakes = {
        "daily_mean": _daily_mean,
        "series": _series,
        "tag_value_exists": lambda *a, **k: True,
        "latest_tag_value": lambda *a, **k: "123",
        "first_tag_value_since": lambda *a, **k: "123",
        "distinct_tag_values": lambda measurements, tag, *a, **k: ["Alcohol"] if tag == "behavior" else ["123"],
        "tag_summaries": lambda *a, **k: {"123": (NOW, 300, 60.0)},
        "list_annotations": lambda since: [("2026-12-01T12:00:00Z", "note", None)],
        "select_rows": lambda *a, **k: [],
        "write_annotation": lambda *a, **k: written.append(a),
        "get_annotation": lambda ts_ns: ("2026-12-01T12:00:00Z", "note", "2026-12-05") if ts_ns == 1 else None,
        "update_annotation": lambda *a: written.append(a),
        "delete_annotation": lambda *a: written.append(a),
        "write_points": lambda *a, **k: written.append(a),
        "delete_point": lambda *a, **k: written.append(a),
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(api.db, name, fake)
    monkeypatch.setattr(api.web, "API_KEY", "")
    return TestClient(api.app)


@pytest.mark.parametrize("path", GET_PATHS)
def test_every_get_endpoint_answers(client, path):
    # TestClient re-raises server errors, including a response that doesn't
    # match its declared model.
    response = client.get(path, params=_required_params(path))
    expected = (404, 501, 503) if path == "/health-data-summary-pdf" else (200, 404, 422)
    assert response.status_code in expected, response.text
    if response.status_code == 422:
        # Our own "not enough data", never a missing or misnamed parameter.
        assert isinstance(response.json()["detail"], str), response.text


@pytest.mark.parametrize(
    "path",
    [
        "/health-trend", "/health-drift", "/health-correlation", "/health-outliers", "/health-weekend-pattern",
        "/health-active-rest-comparison", "/health-lifestyle-effects", "/health-period-comparison",
        "/health-readiness", "/health-heart-rate-recovery", "/health-circadian-rhythm", "/health-sample-entropy",
        "/annotations", "/health-data-summary", "/health-summary", "/health-metric",
    ],
)
def test_main_endpoints_return_results(client, path):
    response = client.get(path, params=_required_params(path))
    assert response.status_code == 200, response.text


def test_trend_reports_its_uncertainty(client):
    trend = client.get("/health-trend", params={"metric": "restingHeartRate"}).json()
    assert trend["direction"] == "inconclusive"  # the fake days are noise
    assert trend["change_ci95_low"] < 0 < trend["change_ci95_high"]


@pytest.mark.parametrize(
    "path, params",
    [
        ("/health-trend", {}),
        ("/health-trend", {"metric": "notAMetric"}),
        ("/health-trend", {"metric": "restingHeartRate", "period_days": 0}),
        ("/health-correlation", {"metric_a": "sleepScore", "metric_b": "totalSteps", "max_lag_days": 15}),
        ("/health-threshold-count", {"metric": "totalSteps", "threshold": 1, "direction": "sideways"}),
    ],
)
def test_bad_parameters_are_rejected(client, path, params):
    assert client.get(path, params=params).status_code == 422


def test_writes_reach_the_database(client, written):
    assert client.post("/annotation", json={"text": "travel"}).status_code == 200
    reading = {"posture": "sitting", "systolic": 120, "diastolic": 80, "pulse": 60}
    assert client.post("/heart-vitals", json=reading).status_code == 200
    assert len(written) == 2
    assert client.post("/heart-vitals", json={**reading, "posture": "lying"}).status_code == 422
    assert client.post("/annotation", json={}).status_code == 422
    assert len(written) == 2


def test_database_failure_is_a_502(client, monkeypatch):
    def broken(*_args, **_kwargs):
        raise api.db.DatabaseError("query", RuntimeError("down"))

    monkeypatch.setattr(api.db, "daily_mean", broken)
    assert client.get("/health-trend", params={"metric": "restingHeartRate"}).status_code == 502


def test_openapi_spec_suits_the_mcp_server():
    operations = [op for methods in SPEC["paths"].values() for op in methods.values()]
    ids = [op["operationId"] for op in operations]
    assert len(ids) == len(set(ids))
    metric = next(p for p in SPEC["paths"]["/health-trend"]["get"]["parameters"] if p["name"] == "metric")
    assert "restingHeartRate" in metric["schema"]["enum"]
    direction = SPEC["components"]["schemas"]["HealthTrendResponse"]["properties"]["direction"]
    assert "inconclusive" in direction["enum"]


def test_api_key_guards_everything_but_health(client, monkeypatch, written):
    monkeypatch.setattr(api.web, "API_KEY", "secret")
    assert client.get("/health").status_code == 200
    for path in ("/openapi.json", "/docs", "/annotations"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(path, headers={"X-API-Key": "secret"}).status_code == 200
        assert client.get(path, headers={"Authorization": "Bearer secret"}).status_code == 200
    assert client.post("/annotation", json={"text": "x"}).status_code == 401
    assert client.delete("/heart-vitals/last").status_code == 401
    assert written == []


def test_trend_compares_28_days_by_default(client):
    assert client.get("/health-trend", params={"metric": "restingHeartRate"}).json()["period_days"] == 28


@pytest.mark.parametrize("edit, status, stored", [
    ({"text": " new "}, 200, (1, 1, "new", "2026-12-05")),
    ({"end_date": None}, 200, (1, 1, "note", None)),
    ({"date": "2026-12-01"}, 200, (1, 1, "note", "2026-12-05")),  # the day it is already on
    ({"date": "2026-12-06"}, 422, None),  # after its end_date
    ({"text": ""}, 422, None),
    ({"date": "December 1st"}, 422, None),
])
def test_editing_a_note_changes_only_what_is_given(client, written, edit, status, stored):
    assert client.patch("/annotation/1", json=edit).status_code == status
    assert written == ([stored] if stored else [])


@pytest.mark.parametrize("note_id, status", [("2", 404), ("9" * 19, 404), ("-1", 422), ("1 OR time > 0", 422)])
def test_unknown_notes_are_left_alone(client, written, note_id, status):
    assert client.patch(f"/annotation/{note_id}", json={"text": "x"}).status_code == status
    assert client.delete(f"/annotation/{note_id}").status_code == status
    assert written == []


GOAL = {"kind": "gain", "rate_pct_per_week": 0.25, "sex": "female", "birth_year": 1990, "height": 170, "strength_training": True}


def _weighed(kg, days_ago=0):
    return [{"date": (api.local_today() - timedelta(days=days_ago)).isoformat(), "weight": kg}]


def test_weight_goal_in_metric_and_imperial_agree(client, written):
    metric = client.post("/health-weight-goal", json={**GOAL, "weigh_ins": _weighed(65)})
    imperial = client.post("/health-weight-goal", json={
        **GOAL, "units": "imperial", "height": 170 / 2.54, "weigh_ins": _weighed(65 / 0.45359237)})
    assert metric.status_code == imperial.status_code == 200, metric.text + imperial.text
    a, b = metric.json(), imperial.json()
    assert (a["weight"], b["weight"]) == (65.0, 143.3) and a["healthy_from"] == pytest.approx(53.5, abs=0.5)
    assert a["calories"] == b["calories"] and a["protein_g"] == b["protein_g"] == 104
    assert a["burn_low"] < a["burn"] < a["calories"] and a["weight_per_week"] == 0.16
    assert not written  # nothing is stored


@pytest.mark.parametrize("change, said", [
    ({"kind": "lose", "rate_pct_per_week": 0.5, "weigh_ins": _weighed(50)}, "already at or under a healthy weight"),
    ({"kind": "lose", "rate_pct_per_week": 0.5, "weigh_ins": _weighed(50, 90)}, "already at or under a healthy weight"),
    ({"kind": "lose", "rate_pct_per_week": 0.5, "target_weight": 45, "weigh_ins": _weighed(70)}, "at least 53.5 kg"),
    ({"rate_pct_per_week": 2, "weigh_ins": _weighed(65)}, "rate must be one of"),
    ({"birth_year": api.local_today().year - 15, "weigh_ins": _weighed(65)}, "adults 19 and over"),
    ({"weigh_ins": _weighed(6)}, "Check `units`"),
    ({"resting_kcal": 20, "weigh_ins": _weighed(65)}, "resting_kcal"),
])
def test_weight_goal_refuses(client, change, said):
    response = client.post("/health-weight-goal", json={**GOAL, **change})
    assert response.status_code == 422 and said in response.text


def test_weight_goal_without_a_recent_weight(client):
    got = client.post("/health-weight-goal", json={**GOAL, "weigh_ins": []}).json()
    assert got["status"] == "needs_weight" and got["calories"] is None
