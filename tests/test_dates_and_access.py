"""Local days, unfinished days, the optional API key and Sample Entropy."""

import math
import random
import statistics
from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import load_api_module

api = load_api_module()

# 9 p.m. on 20 December in New York, already the 21st in UTC.
EVENING_UTC = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)


@pytest.fixture
def new_york_evening(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return EVENING_UTC.astimezone(tz)

    monkeypatch.setattr(api.data, "LOCAL_TZ", "America/New_York")
    for module in (api.data, api.records, api.vitals):
        monkeypatch.setattr(module, "datetime", FixedDatetime)


def _points(first, values):
    return [api.DailyPoint(date=(first + timedelta(days=i)).isoformat(), value=v) for i, v in enumerate(values)]


def test_evening_note_keeps_its_local_date(new_york_evening, monkeypatch):
    stored = []
    monkeypatch.setattr(api.db, "write_annotation", lambda ts_ns, text, end=None: stored.append((ts_ns, text, end)))
    api.create_annotation(api.AnnotationRequest(text="late coffee"))
    written = datetime.fromtimestamp(stored[0][0] / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(api.db, "list_annotations", lambda since: [(written, "late coffee", None)])
    assert api.list_annotations(days=7).annotations[0]["date"] == "2026-12-20"


@pytest.mark.parametrize("zone", ["America/New_York", "UTC", "Pacific/Auckland"])
def test_dated_note_stays_on_its_day(monkeypatch, zone):
    monkeypatch.setattr(api.data, "LOCAL_TZ", zone)
    stored = []
    monkeypatch.setattr(api.db, "write_annotation", lambda ts_ns, text, end=None: stored.append(ts_ns))
    timestamp = api.create_annotation(api.AnnotationRequest(text="x", date="2026-12-20")).timestamp
    assert api.local_date(timestamp) == "2026-12-20"


def test_nanosecond_timestamps_are_read():
    assert api.local_date("2026-12-20T12:00:00.123456789Z") == "2026-12-20"


def test_staleness_counts_local_days(new_york_evening):
    # Two local days old, the limit. In UTC it would already look like three.
    points = _points(date(2026, 12, 12), [50.0] * 7)
    is_stale, *_ = api.assess_data_quality("DailyStats", points, 7)
    assert is_stale is False


def test_recovery_reports_the_local_activity_date(monkeypatch):
    monkeypatch.setattr(api.data, "LOCAL_TZ", "America/New_York")
    monkeypatch.setattr(api.db, "latest_tag_value", lambda *a: "1")
    series = [(EVENING_UTC + timedelta(seconds=s), 150.0 - s / 3) for s in range(90)]
    monkeypatch.setattr(api.db, "series", lambda *a, **k: series)
    assert api.get_health_heart_rate_recovery(activity_id=None).activity_date == "2026-12-20"


def test_circadian_days_are_local(monkeypatch):
    # Four full New York days, awake 8:00-22:00 local.
    monkeypatch.setattr(api.data, "LOCAL_TZ", "America/New_York")
    start = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)  # local midnight
    series = [(start + timedelta(hours=h), 500.0 if 8 <= h % 24 < 22 else 0.0) for h in range(96)]
    monkeypatch.setattr(api.db, "series", lambda *a, **k: series)
    r = api.get_health_circadian_rhythm(days=14)
    assert r.day_count == 4  # five UTC dates
    assert r.relative_amplitude == 1.0


def test_outliers_and_mean_ignore_todays_running_total(monkeypatch):
    today = api.local_today()
    points = _points(today - timedelta(days=13), [8000.0 + 100 * (i % 4) for i in range(13)] + [200.0])
    monkeypatch.setattr(api.data, "query_daily", lambda *a, **k: points)
    assert api.get_health_outliers(metric="totalSteps", days=14).outliers == []
    r = api.build_health_metric_response("totalSteps", 14)
    assert r.latest.value == 200.0  # still reported
    assert r.min.value == 8000.0 and r.mean > 8000


def test_threshold_count_waits_for_todays_total(monkeypatch):
    points = _points(api.local_today() - timedelta(days=3), [9000.0, 5000.0, 9000.0, 200.0])
    monkeypatch.setattr(api.data, "query_daily", lambda *a, **k: points)

    def count(direction):
        r = api.get_health_threshold_count(metric="totalSteps", days=7, threshold=8000, direction=direction)
        return r.days_meeting_threshold, r.point_count

    assert count("at_least") == (2, 3)
    assert count("at_most") == (1, 3)
    points[-1].value = 8500.0  # goal reached: today counts
    assert count("at_least") == (3, 4)


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({"x-api-key": "secret"}, True),
        ({"authorization": "Bearer secret"}, True),
        ({"authorization": "Basic secret"}, False),
        ({"x-api-key": "wrong"}, False),
        ({"x-api-key": "s\u00e9cret"}, False),
        ({}, False),
    ],
)
def test_api_key(monkeypatch, headers, expected):
    monkeypatch.setattr(api.web, "API_KEY", "secret")
    assert api.web.has_api_key(headers) is expected


def test_no_api_key_configured_allows_all(monkeypatch):
    monkeypatch.setattr(api.web, "API_KEY", "")
    assert api.web.has_api_key({}) is True


def test_sample_entropy_matches_the_definition():
    """Against a direct count of every pair of templates."""
    rng = random.Random(2)

    def pairs(rr, length, count, r):
        t = [rr[i:i + length] for i in range(count)]
        return sum(max(abs(x - y) for x, y in zip(a, b)) < r for i, a in enumerate(t) for b in t[:i])

    for _ in range(20):
        rr = [round(0.8 + rng.gauss(0, 0.05), 3) for _ in range(rng.randint(20, 90))]
        r = 0.2 * statistics.stdev(rr) * rng.choice([1, 3])
        b, a = pairs(rr, 2, len(rr) - 1, r), pairs(rr, 3, len(rr) - 2, r)
        assert api.compute_sample_entropy(rr, 2, r) == (-math.log(a / b) if a and b else None)
