"""The extension hooks: extra metrics with a tag filter or a ratio, and
the readiness HRV override."""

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

    monkeypatch.setattr(api, "query_daily", fake_query)


def test_readiness_without_override_reports_wrist(monkeypatch):
    _patch_readiness_inputs(monkeypatch)
    monkeypatch.setattr(api, "READINESS_HRV_OVERRIDE", None)
    r = api.get_health_readiness()
    assert r.hrv_source == "wrist_overnight"
    assert r.hrv_value == 44 and r.wrist_hrv_value == 44
    assert r.hrv_z_score == r.wrist_hrv_z_score
    assert r.hrv_weight == api.READINESS_WEIGHT_HRV_WRIST


def test_readiness_override_replaces_hrv(monkeypatch):
    _patch_readiness_inputs(monkeypatch)
    seen = []

    def override(latest_date):
        seen.append(latest_date)
        return {"value": 61.0, "z_score": 2.0, "baseline_point_count": 3, "source": "chest_strap_morning", "weight": 1.0}

    monkeypatch.setattr(api, "READINESS_HRV_OVERRIDE", override)
    r = api.get_health_readiness()
    assert seen == ["2026-12-06"]
    assert (r.hrv_source, r.hrv_value, r.hrv_z_score, r.hrv_weight) == ("chest_strap_morning", 61.0, 2.0, 1.0)
    assert r.wrist_hrv_value == 44
    assert r.baseline_point_count == 3
