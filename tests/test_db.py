"""Unit tests for db.py's InfluxDB backend: the InfluxQL it builds and how
it reads results. The PostgreSQL backend needs a real database; see the
README's Development section for the parity check."""

from datetime import timedelta

import pytest

from conftest import load_api_module

api = load_api_module()
db = api.db


@pytest.fixture
def captured(monkeypatch):
    """Record each InfluxQL query and answer with the series queued in
    `responses` (None = no series)."""
    state = {"queries": [], "responses": []}

    def fake_series(query):
        state["queries"].append(query)
        return state["responses"].pop(0) if state["responses"] else None

    monkeypatch.setattr(db, "_influx_series", fake_series)
    return state


def test_daily_mean_local_tz_clause(captured):
    captured["responses"].append([{"values": [["2026-12-01T00:00:00-05:00", 51.5], ["2026-12-02T00:00:00-05:00", None]]}])
    rows = db.daily_mean("DailyStats", "restingHeartRate", 7, 0, "America/New_York")
    assert rows == [("2026-12-01", 51.5)]
    assert captured["queries"][0] == (
        'SELECT mean("restingHeartRate") FROM "DailyStats" WHERE time > now()-7d '
        "GROUP BY time(1d) fill(null) tz('America/New_York')"
    )


def test_daily_mean_utc_has_no_tz_clause_and_offset_window(captured):
    db.daily_mean("VO2_Max", "VO2_max_value", 14, 14, "UTC")
    query = captured["queries"][0]
    assert "tz(" not in query
    assert "time > now()-28d AND time < now()-14d" in query


def test_series_conditions_and_escaping(captured):
    captured["responses"].append([{"values": [["2026-12-01T10:00:00.123456789Z", 140], ["2026-12-01T10:00:01Z", None]]}])
    rows = db.series("ActivityGPS", "HeartRate", since=timedelta(days=2), min_value=0,
                     tag=("ActivityID", "it's"), descending=True, limit=1)
    assert captured["queries"][0] == (
        'SELECT "HeartRate" FROM "ActivityGPS" WHERE time > now()-172800s AND "HeartRate" >= 0 '
        "AND \"ActivityID\" = 'it\\'s' ORDER BY time DESC LIMIT 1"
    )
    assert len(rows) == 1
    assert rows[0][0].isoformat() == "2026-12-01T10:00:00.123456+00:00"
    assert rows[0][1] == 140


def test_latest_tag_value_reads_tag_column(captured):
    captured["responses"].append([{"columns": ["time", "HeartRate", "ActivityID"],
                                   "values": [["2026-12-01T10:00:00Z", 120, "987"]]}])
    assert db.latest_tag_value("ActivityGPS", "HeartRate", "ActivityID") == "987"


def test_first_tag_value_since(captured):
    captured["responses"].append([{"tags": {"ActivityID": "111"}, "values": [["1970-01-01T00:00:00Z", 5]]}])
    assert db.first_tag_value_since("ActivityGPS", "HeartRate", "ActivityID", timedelta(minutes=30)) == "111"
    assert 'time > now()-1800s GROUP BY "ActivityID"' in captured["queries"][0]


def test_no_series_means_empty(captured):
    assert db.daily_mean("DailyStats", "restingHeartRate", 7, 0, "UTC") == []
    assert db.series("StepsIntraday", "StepsCount") == []
    assert db.latest_tag_value("ActivityGPS", "HeartRate", "ActivityID") is None
    assert db.first_tag_value_since("ActivityGPS", "HeartRate", "ActivityID", timedelta(minutes=5)) is None
    assert db.list_annotations(timedelta(days=30)) == []


def test_format_time_matches_influx_style():
    from datetime import datetime, timezone

    assert db.format_time(datetime(2026, 12, 1, 10, 0, 5, tzinfo=timezone.utc)) == "2026-12-01T10:00:05Z"


def test_database_error_is_a_502():
    err = db.DatabaseError("query", RuntimeError("down"))
    assert err.status_code == 502
    assert "query failed: down" in err.detail


def test_daily_mean_tag_filter(captured):
    db.daily_mean("BloodPressure", "systolic", 7, 0, "UTC", {"posture": "sitting"})
    assert "time > now()-7d AND \"posture\" = 'sitting' GROUP BY" in captured["queries"][0]


def test_annotation_end_date_line_and_list(monkeypatch, captured):
    lines = []

    class Resp:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(db.requests, "post", lambda url, params=None, data=None, timeout=None: lines.append(data) or Resp())
    db.write_annotation(5, 'say "hi"', "2027-01-03")
    db.write_annotation(6, "plain")
    assert lines == ['HealthAnnotations text="say \\"hi\\"",end_date="2027-01-03" 5', 'HealthAnnotations text="plain" 6']

    captured["responses"].append([{"columns": ["time", "text", "end_date"],
                                   "values": [["2026-12-19T12:00:00Z", "break", "2027-01-03"],
                                              ["2026-12-20T12:00:00Z", "note", None]]}])
    captured["responses"].append([{"columns": ["time", "text"], "values": [["2026-12-01T12:00:00Z", "old note"]]}])
    assert db.list_annotations(timedelta(days=30)) == [
        ("2026-12-19T12:00:00Z", "break", "2027-01-03"), ("2026-12-20T12:00:00Z", "note", None)]
    assert db.list_annotations(timedelta(days=30)) == [("2026-12-01T12:00:00Z", "old note", None)]
    assert captured["queries"][0].startswith("SELECT text, end_date FROM HealthAnnotations")


@pytest.mark.parametrize("timestamp, ns", [
    ("2026-12-19T12:00:00Z", 1797681600_000000000),
    ("2026-12-19T12:00:00.5Z", 1797681600_500000000),
    ("2026-12-19T12:00:00.123456789Z", 1797681600_123456789),
])
def test_time_to_ns_keeps_every_digit(timestamp, ns):
    assert db.time_to_ns(timestamp) == ns


def test_moving_a_note_writes_the_new_one_before_deleting_the_old(monkeypatch):
    sent = []

    class Resp:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(db.requests, "post", lambda url, params=None, data=None, timeout=None: sent.append(data or params["q"]) or Resp())
    db.update_annotation(5, 9, "note")
    assert sent == ['HealthAnnotations text="note",end_date="" 9', 'DELETE FROM "HealthAnnotations" WHERE time = 5']
    sent.clear()
    db.update_annotation(5, 5, "note", "2026-12-20")
    assert sent == ['HealthAnnotations text="note",end_date="2026-12-20" 5']
