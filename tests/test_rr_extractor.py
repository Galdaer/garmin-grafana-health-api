"""The R-R extractor: token handling, beat timestamps, and which
activities a scheduled run downloads."""

import base64
import importlib.util
import json
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from conftest import REPO_ROOT, load_api_module

load_api_module()  # installs the stubs and puts api/ on sys.path
_spec = importlib.util.spec_from_file_location("rr_extractor", REPO_ROOT / "api" / "rr_extractor.py")
rr = importlib.util.module_from_spec(_spec)
sys.modules["rr_extractor"] = rr
_spec.loader.exec_module(rr)


def _jwt(exp):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def test_rfc3339_ns_matches_influx_format():
    assert rr._rfc3339_ns(1752367173_123456789) == "2025-07-13T00:39:33.123456789Z"
    assert rr._rfc3339_ns(1752367173_500000000) == "2025-07-13T00:39:33.5Z"
    assert rr._rfc3339_ns(1752367173_000000000) == "2025-07-13T00:39:33Z"


def test_token_expiry_read_from_jwt():
    remaining = rr._seconds_until_expiry({"di_token": _jwt(time.time() + 3600)})
    assert 3590 < remaining <= 3600
    assert rr._seconds_until_expiry({"di_token": "not-a-jwt"}) is None
    assert rr._seconds_until_expiry({}) is None


def test_token_about_to_expire_is_not_used(tmp_path, monkeypatch):
    (tmp_path / "garmin_tokens.json").write_text(json.dumps({"di_token": _jwt(time.time() + 300)}))
    monkeypatch.setattr(rr, "TOKEN_DIR", str(tmp_path))
    with pytest.raises(Exception) as exc_info:
        rr.get_garmin_client()  # fails before garminconnect is even imported
    assert exc_info.value.status_code == 503


def test_missing_token_file_is_a_502(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "TOKEN_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(Exception) as exc_info:
        rr.get_garmin_client()
    assert exc_info.value.status_code == 502


class _Msg:
    def __init__(self, values):
        self._values = values

    def get_values(self):
        return self._values


class _Fit:
    def __init__(self, records, hrv):
        self._messages = {"record": [_Msg(r) for r in records], "hrv": [_Msg({"time": t}) for t in hrv]}

    def get_messages(self, kind):
        return self._messages[kind]


def test_beat_times_are_running_sums_from_first_record():
    start = datetime(2026, 7, 13, 0, 39, 33)  # FIT timestamps are naive UTC
    fit = _Fit([{"timestamp": start}], [(0.8, 0.9, None, None, None), (1.0,)])
    rr_series, times = rr.extract_rr_series_with_timestamps(fit)
    assert rr_series == [0.8, 0.9, 1.0]
    base = start.replace(tzinfo=timezone.utc)
    assert times == [base + timedelta(seconds=s) for s in (0.8, 1.7, 2.7)]


def test_zero_length_interval_is_dropped():
    # Seen in a real HRM-200 file: a 0.0 between two normal beats.
    fit = _Fit([{"timestamp": datetime(2026, 8, 19, 22, 23, 47)}], [(0.572, 0.572, 0.0, 0.576)])
    rr_series, times = rr.extract_rr_series_with_timestamps(fit)
    assert rr_series == [0.572, 0.572, 0.576]
    assert len(set(times)) == 3


def test_pending_skips_extracted_wrist_only_and_recent_errors(monkeypatch):
    now_ns = time.time_ns()
    hour_ns = 3600 * 1_000_000_000

    def fake_distinct(measurements, tag, since=None, tags=None):
        if measurements == [rr.RR_MEASUREMENT]:
            return ["1"]
        return ["1", "2", "3", "4", "5"]

    checked = [
        {"time_ns": now_ns - 100 * hour_ns, "ActivityID": "2", "result": "no_hrv_data"},  # never again
        {"time_ns": now_ns - 1 * hour_ns, "ActivityID": "3", "result": "error"},  # too recent to retry
        {"time_ns": now_ns - 10 * hour_ns, "ActivityID": "4", "result": "error"},  # due a retry
    ]
    monkeypatch.setattr(rr.db, "distinct_tag_values", fake_distinct)
    monkeypatch.setattr(rr.db, "select_rows", lambda *a, **k: checked)
    assert rr.pending_activity_ids() == [4, 5]


def test_wrist_only_activity_is_marked_checked(monkeypatch):
    marks = []
    monkeypatch.setattr(rr, "get_garmin_client", lambda: object())
    monkeypatch.setattr(rr, "download_and_parse_fit", lambda c, a: _Fit([{"timestamp": datetime(2026, 1, 1)}], []))
    monkeypatch.setattr(rr, "_mark_checked", lambda a, result: marks.append((a, result)))
    with pytest.raises(Exception) as exc_info:
        rr.extract_rr(9)
    assert exc_info.value.status_code == 422
    assert marks == [(9, "no_hrv_data")]


def test_extract_writes_one_batch_with_selector(monkeypatch):
    writes = []
    start = datetime(2026, 7, 13, 0, 39, 33)
    monkeypatch.setattr(rr, "get_garmin_client", lambda: object())
    monkeypatch.setattr(rr, "download_and_parse_fit", lambda c, a: _Fit([{"timestamp": start}], [(0.5, 0.5)]))
    monkeypatch.setattr(rr, "lookup_activity_selector", lambda a: "20260713T003933UTC-walking")
    monkeypatch.setattr(rr.db, "write_points", lambda m, pts: writes.append((m, pts)))
    r = rr.extract_rr(7)
    assert (r.rr_interval_count, r.implied_mean_hr_bpm) == (2, 120.0)
    [(measurement, points)] = writes
    assert measurement == "HRV_RR_Intervals" and len(points) == 2
    assert points[0][1] == {"ActivityID": "7", "ActivitySelector": "20260713T003933UTC-walking"}
    assert points[0][2] == {"RRInterval": 0.5}


def test_file_without_timestamps_is_marked_for_retry(monkeypatch):
    marks = []
    monkeypatch.setattr(rr, "get_garmin_client", lambda: object())
    monkeypatch.setattr(rr, "download_and_parse_fit", lambda c, a: _Fit([], [(0.5,)]))
    monkeypatch.setattr(rr, "_mark_checked", lambda a, result: marks.append((a, result)))
    with pytest.raises(Exception) as exc_info:
        rr.extract_rr(3)
    assert exc_info.value.status_code == 502 and marks == [(3, "error")]


def test_mark_failure_does_not_hide_the_real_error(monkeypatch):
    def down(*_a):
        raise rr.db.DatabaseError("write", RuntimeError("down"))

    monkeypatch.setattr(rr.db, "write_points", down)
    rr._mark_checked(4, "error")  # logged, not raised
