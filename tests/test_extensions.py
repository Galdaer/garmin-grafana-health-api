"""Extra metrics with a tag filter or a ratio, the built-in blood-pressure
metrics, and readiness choosing between wrist and chest-strap HRV."""

import math
import statistics
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from conftest import load_api_module

api = load_api_module()


def test_tagged_field_metric(monkeypatch):
    calls = []

    def fake_daily_mean(measurement, field, days, offset_days, bucket_tz, tags=None):
        calls.append((measurement, field, tags))
        return [("2026-12-01", 121.456)]

    monkeypatch.setattr(api.db, "daily_mean", fake_daily_mean)
    monkeypatch.setitem(api.METRIC_QUERIES, "bp_sys", {"measurement": "BP", "field": "systolic", "tags": {"posture": "sitting"}})
    points = api.query_daily("bp_sys", "BP", 7)
    assert calls == [("BP", "systolic", {"posture": "sitting"})]
    assert [(p.date, p.value) for p in points] == [("2026-12-01", 121.46)]


def test_ratio_metric_skips_missing_and_zero_days(monkeypatch):
    series = {
        "fat": [("2026-12-01", 10.0), ("2026-12-02", 12.0), ("2026-12-03", 9.0)],
        "muscle": [("2026-12-01", 40.0), ("2026-12-03", 0.0), ("2026-12-04", 41.0)],
    }
    monkeypatch.setattr(api.db, "daily_mean", lambda m, field, *a, **k: series[field])
    monkeypatch.setitem(api.METRIC_QUERIES, "ratio", {"measurement": "Scale", "ratio": ("fat", "muscle")})
    points = api.query_daily("ratio", "Scale", 7)
    assert [(p.date, p.value) for p in points] == [("2026-12-01", 0.25)]


def _patch_readiness_inputs(monkeypatch):
    values = {
        "restingHeartRate": [55, 56, 54, 55, 57, 55],
        "avgOvernightHrv": [40, 42, 41, 39, 43, 44],
        "sleepScore": [80, 78, 82, 79, 81, 80],
    }

    def fake_query(metric, measurement, days, offset_days=0):
        return [api.DailyPoint(date=f"2026-12-0{i + 1}", value=v) for i, v in enumerate(values[metric])]

    monkeypatch.setattr(api.data, "query_daily", fake_query)


def _morning(date, ln_rmssd):
    return api.MorningHrvReading(
        date=date, activity_id="1", start_local=f"{date} 07:00", duration_seconds=240, analysed_seconds=180,
        mean_hr=60, pct_beats_corrected=0.0, rmssd_ms=round(2.718281828 ** ln_rmssd, 2), ln_rmssd=ln_rmssd,
    )


def test_readiness_without_chest_strap_reports_wrist(monkeypatch):
    _patch_readiness_inputs(monkeypatch)
    monkeypatch.setattr(api.beats, "collect_morning_hrv", lambda days: [])
    r = api.get_health_readiness()
    assert r.hrv_source == "wrist_overnight"
    assert r.hrv_value == 44 and r.wrist_hrv_value == 44
    assert r.hrv_z_score == r.wrist_hrv_z_score
    assert r.hrv_weight == api.READINESS_WEIGHT_HRV_WRIST


def test_readiness_uses_chest_strap_with_enough_baseline(monkeypatch):
    _patch_readiness_inputs(monkeypatch)
    baseline = [_morning(f"2026-11-2{i}", 4.0 + i * 0.01) for i in range(5)]
    monkeypatch.setattr(api.beats, "collect_morning_hrv", lambda days: baseline + [_morning("2026-12-06", 4.2)])
    r = api.get_health_readiness()
    assert (r.hrv_source, r.hrv_weight) == ("chest_strap_morning", api.READINESS_WEIGHT_HRV_CHEST)
    assert r.hrv_z_score > 2 and r.wrist_hrv_value == 44
    assert r.baseline_point_count == 5


def test_readiness_keeps_wrist_when_chest_baseline_is_short(monkeypatch):
    _patch_readiness_inputs(monkeypatch)
    short = [_morning(f"2026-11-2{i}", 4.0) for i in range(4)] + [_morning("2026-12-06", 4.2)]
    monkeypatch.setattr(api.beats, "collect_morning_hrv", lambda days: short)
    assert api.get_health_readiness().hrv_source == "wrist_overnight"


def _patch_dated_readiness(monkeypatch, last_day_ago):
    """20 days of each metric, ending last_day_ago[metric] days before today."""
    today = datetime.now(ZoneInfo(api.data.LOCAL_TZ)).date()

    def fake_query(metric, measurement, days, offset_days=0):
        end = today - timedelta(days=last_day_ago.get(metric, 0))
        return [api.DailyPoint(date=str(end - timedelta(days=19 - i)), value=50.0 + i % 4) for i in range(20)]

    monkeypatch.setattr(api.data, "query_daily", fake_query)
    monkeypatch.setattr(api.beats, "collect_morning_hrv", lambda days: [])
    return today


def test_readiness_today_is_not_stale(monkeypatch):
    today = _patch_dated_readiness(monkeypatch, {})
    r = api.get_health_readiness()
    assert r.date == str(today)
    assert r.is_stale is False and r.data_quality_note is None


def test_readiness_uses_one_shared_day_and_says_it_is_old(monkeypatch):
    today = _patch_dated_readiness(monkeypatch, {"sleepScore": 10})
    r = api.get_health_readiness()
    assert r.date == str(today - timedelta(days=10))
    assert r.is_stale is True
    assert "sleepScore" in r.data_quality_note and "10 day" in r.data_quality_note
    # Days after the scored day must not leak into its baseline.
    assert r.baseline_point_count == 9


def test_readiness_without_a_shared_day_404s(monkeypatch):
    _patch_dated_readiness(monkeypatch, {"sleepScore": 25})
    with pytest.raises(Exception) as exc_info:
        api.get_health_readiness()
    assert getattr(exc_info.value, "status_code", None) == 404


def test_blood_pressure_metrics_are_built_in():
    assert api.METRIC_QUERIES["bp_systolic_standing"] == {
        "measurement": "HeartVitalsManual", "field": "systolic", "tags": {"posture": "standing"}
    }
    assert api.MEASUREMENT_BY_METRIC["bp_pulse_sitting"] == "HeartVitalsManual"


@pytest.mark.parametrize("shift_sd, label", [
    (0.9, "typical"), (-0.9, "typical"), (1.1, "well_recovered"), (-1.1, "possible_incomplete_recovery"),
])
def test_readiness_labels_start_at_one_sd(monkeypatch, shift_sd, label):
    """Every signal shifted by the same number of its own SDs, so the
    composite is that number too."""
    today = datetime.now(ZoneInfo(api.data.LOCAL_TZ)).date()

    def fake_query(metric, measurement, days, offset_days=0):
        history = [50.0 + (1 if i % 2 else -1) for i in range(30)]
        better = -1 if metric == "restingHeartRate" else 1
        if metric == "avgOvernightHrv":  # compared on a log scale
            logs = [math.log(v) for v in history]
            latest = math.exp(statistics.mean(logs) + shift_sd * statistics.stdev(logs))
        else:
            latest = statistics.mean(history) + better * shift_sd * statistics.stdev(history)
        return [api.DailyPoint(date=str(today - timedelta(days=30 - i)), value=v) for i, v in enumerate([*history, latest])]

    monkeypatch.setattr(api.data, "query_daily", fake_query)
    monkeypatch.setattr(api.beats, "collect_morning_hrv", lambda days: [])
    r = api.get_health_readiness()
    assert r.readiness_z_score == pytest.approx(shift_sd, abs=0.002)
    assert r.interpretation == label
