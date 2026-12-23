"""Unit tests for the API's statistics logic.

Golden values were hand-verified against real InfluxDB data. These tests
lock in behavior after several real bugs were found and fixed (log-space
SWC leaking into the raw-units field, tie-breaking inconsistency, MAD
zero-division, lag sign conventions)."""

import math
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from conftest import load_api_module

api = load_api_module()


def _points(pairs):
    return [api.DailyPoint(date=d, value=v) for d, v in pairs]


def _recent_dates(count, end_days_ago=0):
    """`count` consecutive YYYY-MM-DD strings ending `end_days_ago` days
    before today in the API's local time zone, oldest first. Using UTC here
    would put "today" a day off from the API in the evening for anyone west
    of UTC, so tests that drop today's partial totals would fail then."""
    today = datetime.now(ZoneInfo(api.data.LOCAL_TZ)).date()
    return [
        (today - timedelta(days=end_days_ago + count - 1 - i)).strftime("%Y-%m-%d")
        for i in range(count)
    ]


# A real 14-day restStressPercentage window where 74.91 was the sole outlier at z=3.553 (just over the 3.5 cutoff - a
# genuine boundary case).
STRESS_14D = [74.91, 45.42, 26.64, 25.1, 33.94, 44.16, 12.84,
              33.45, 19.42, 26.98, 35.48, 34.03, 32.69, 53.65]


class TestModifiedZScores:
    def test_real_outlier_case(self):
        median, mad, z_scores = api.compute_modified_z_scores(STRESS_14D)
        assert median == pytest.approx(33.695)
        assert mad == pytest.approx(7.825)
        flagged = [z for z in z_scores if abs(z) > api.MODIFIED_Z_SCORE_THRESHOLD]
        assert len(flagged) == 1
        assert flagged[0] == pytest.approx(3.5525, abs=1e-3)

    def test_constant_series_no_zero_division(self):
        median, mad, z_scores = api.compute_modified_z_scores([8.8] * 15)
        assert median == 8.8
        assert mad == 0.0
        assert z_scores == [0.0] * 15


class TestCorrelationStrength:
    @pytest.mark.parametrize(
        "r,expected",
        [
            (0.05, "none"), (-0.09, "none"),
            (0.1, "weak"), (0.29, "weak"),
            (0.3, "moderate"), (-0.49, "moderate"),
            (0.5, "strong"), (0.69, "strong"),
            (0.7, "very strong"), (-1.0, "very strong"),
        ],
    )
    def test_bands(self, r, expected):
        assert api.classify_correlation_strength(r) == expected


class TestDetectGap:
    def test_interior_gap_detected(self):
        dates = _recent_dates(14)
        kept = dates[:4] + dates[9:]  # 5 consecutive missing days
        points = _points([(d, 50.0) for d in kept])
        assert api.detect_gap("DailyStats", points, 14) == 5

    def test_complete_window_no_gap(self):
        points = _points([(d, 50.0) for d in _recent_dates(14)])
        assert api.detect_gap("DailyStats", points, 14) is None

    def test_below_threshold_gap_ignored(self):
        dates = _recent_dates(14)
        kept = dates[:6] + dates[8:]  # only 2 consecutive missing days
        points = _points([(d, 50.0) for d in kept])
        assert api.detect_gap("DailyStats", points, 14) is None

    def test_non_daily_cadence_never_gaps(self):
        # VO2 max updates roughly weekly - "gap" is only defined for
        # measurements with a daily cadence, regardless of how thin the data.
        points = _points([(_recent_dates(1)[0], 45.0)])
        assert api.detect_gap("VO2_Max", points, 90) is None

    def test_leading_gap_reported(self):
        # Data starts 13 days after the window opens (pipeline younger than
        # the requested window) - detect_gap reports THAT a gap exists; the
        # notification-suppression judgment lives downstream, not here.
        points = _points([(d, 50.0) for d in _recent_dates(17)])
        assert api.detect_gap("DailyStats", points, 30) == 13


class TestAssessDataQuality:
    def test_absolute_sparsity_floor(self):
        # 1 point over 7 days at weekly cadence is a 100% coverage ratio -
        # the absolute <3 floor must still flag it (real VO2_max_value bug).
        points = _points([(_recent_dates(1)[0], 42.7)])
        _, is_sparse, _, _ = api.assess_data_quality("VO2_Max", points, 7)
        assert is_sparse

    def test_stale_detection(self):
        points = _points([(d, 50.0) for d in _recent_dates(7, end_days_ago=5)])
        is_stale, _, _, note = api.assess_data_quality("DailyStats", points, 14)
        assert is_stale
        assert "days old" in note


class TestHealthTrendSWC:
    """Direct calls to the endpoint function with query_daily
    monkeypatched - FastAPI Query defaults are bypassed by explicit args."""

    def _patch(self, monkeypatch, current_values, previous_values, end_days_ago=0):
        """The two windows back to back, ending today unless told otherwise."""
        values = list(previous_values) + list(current_values)
        points = _points(list(zip(_recent_dates(len(values), end_days_ago), values)))
        monkeypatch.setattr(api.data, "query_daily", lambda metric, measurement, days, offset_days=0: points)

    def test_hrv_log_transform_reports_raw_units_swc(self, monkeypatch):
        # THE bug this session: the HRV branch reported log-space SD (~0.09)
        # instead of raw units (~4.39). Golden values hand-verified live.
        previous = [61, 58, 50, 63, 56, 57, 37]
        self._patch(monkeypatch, [58.14] * 7, previous)
        t = api.get_health_trend(metric="avgOvernightHrv", period_days=7)
        assert t.smallest_worthwhile_change == pytest.approx(4.3861, abs=1e-4)
        assert t.coefficient_of_variation == pytest.approx(16.08, abs=0.01)
        # Smaller than the threshold, but 7 days can't rule a real change out.
        assert t.percent_change == pytest.approx(6.54, abs=0.01)
        assert t.direction == "inconclusive"
        # The range is in ms too, around the difference of 3.57.
        assert t.change_ci95_low < 0 < 3.57 < t.change_ci95_high < 20

    def test_noisy_metric_gets_wide_stable_band(self, monkeypatch):
        # Real restStressPercentage baseline: a -8.9% change in a metric this
        # noisy must not be called a decrease.
        previous = [33.45, 19.42, 26.98, 35.48, 34.03, 32.69, 65.4]
        self._patch(monkeypatch, [32.21] * 7, previous, end_days_ago=1)
        t = api.get_health_trend(metric="restStressPercentage", period_days=7)
        assert t.smallest_worthwhile_change == pytest.approx(7.1858, abs=1e-4)
        assert t.direction == "inconclusive"

    def test_large_clear_change_is_reported(self, monkeypatch):
        self._patch(monkeypatch, [60, 61, 59, 60, 62, 60, 61], [50, 51, 49, 50, 52, 50, 51])
        t = api.get_health_trend(metric="restingHeartRate", period_days=7)
        assert t.direction == "increasing"
        assert 0 < t.change_ci95_low < 10 < t.change_ci95_high

    def test_stable_needs_enough_days_to_rule_out_a_change(self, monkeypatch):
        values = [50 + (i * 7 % 5) for i in range(180)]
        self._patch(monkeypatch, values[90:], values[:90])
        assert api.get_health_trend(metric="restingHeartRate", period_days=90).direction == "stable"
        assert api.get_health_trend(metric="restingHeartRate", period_days=7).direction == "inconclusive"

    def test_todays_partial_total_is_left_out(self, monkeypatch):
        self._patch(monkeypatch, [8000 + 100 * (i % 3) for i in range(7)] + [300], [8000 + 100 * (i % 3) for i in range(7)])
        for metric in ("totalSteps", "totalDistanceMeters", "activeKilocalories"):
            t = api.get_health_trend(metric=metric, period_days=7)
            assert t.current_period.endswith(_recent_dates(1, end_days_ago=1)[0])
            assert (t.current_point_count, t.previous_point_count) == (7, 7)
            assert t.current_mean > 8000

    def test_unfinished_calm_share_and_battery_low_are_left_out(self, monkeypatch):
        # Garmin's restStressPercentage is the calm share of the day so far:
        # an hour after midnight it read 94.74 against a usual 19.
        full = [19.0 + (i % 5) for i in range(29)]
        pts = _points(list(zip(_recent_dates(30), full + [94.74])))
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: pts)
        for metric in ("restStressPercentage", "bodyBatteryLowestValue"):
            r = api.get_health_outliers(metric=metric, days=30)
            assert (r.outliers, r.point_count) == ([], 29)

    def test_finished_day_can_still_be_an_outlier(self, monkeypatch):
        full = [19.0 + (i % 5) for i in range(28)] + [94.74]
        dates = _recent_dates(29, end_days_ago=1)
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: _points(list(zip(dates, full))))
        r = api.get_health_outliers(metric="restStressPercentage", days=30)
        assert [o.date for o in r.outliers] == [dates[-1]]

    def test_threshold_count_waits_for_the_day_to_end(self, monkeypatch):
        # Unlike steps, the calm share can fall back below the threshold.
        pts = _points(list(zip(_recent_dates(3), [20.0, 60.0, 95.0])))
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: pts)
        r = api.get_health_threshold_count(metric="restStressPercentage", days=3, threshold=50, direction="at_least")
        assert (r.point_count, r.days_meeting_threshold) == (2, 1)
        r = api.get_health_threshold_count(metric="totalSteps", days=3, threshold=50, direction="at_least")
        assert (r.point_count, r.days_meeting_threshold) == (3, 2)

    def test_vo2_max_uses_fixed_thresholds(self, monkeypatch):
        self._patch(monkeypatch, [43.0] * 28, [42.7])
        t = api.get_health_trend(metric="VO2_max_value", period_days=15)
        assert t.smallest_worthwhile_change is None
        assert t.coefficient_of_variation is None
        assert t.change_ci95_low is None
        assert t.direction == "stable"  # +0.3 is under the 1.75 mL/kg/min threshold

    def test_single_reading_baseline_is_flagged(self, monkeypatch):
        # The demo-data case: 90 days requested on 91 days of history, so
        # the previous window holds one reading: nothing to conclude from.
        self._patch(monkeypatch, [52.0] * 90, [55.0])
        t = api.get_health_trend(metric="restingHeartRate", period_days=90)
        assert t.previous_point_count == 1
        assert t.previous_is_sparse is True
        assert t.is_sparse is False
        assert t.direction == "inconclusive"
        assert "comparison window has only 1 data point" in t.data_quality_note

    def test_full_baseline_not_flagged(self, monkeypatch):
        self._patch(monkeypatch, [52.0] * 7, [53.0, 52.0, 54.0, 53.0, 52.0, 53.0, 54.0])
        t = api.get_health_trend(metric="restingHeartRate", period_days=7)
        assert t.previous_is_sparse is False
        assert t.data_quality_note is None

    def test_no_baseline_data_raises_404(self, monkeypatch):
        self._patch(monkeypatch, [43.0] * 3, [])
        with pytest.raises(Exception) as exc_info:
            api.get_health_trend(metric="VO2_max_value", period_days=15)
        assert getattr(exc_info.value, "status_code", None) == 404


class TestHealthOutliersEndpoint:
    def _patch(self, monkeypatch, values):
        points = _points([(d, v) for d, v in zip(_recent_dates(len(values), end_days_ago=1), values)])

        def fake_query(metric, measurement, days, offset_days=0):
            return points

        monkeypatch.setattr(api.data, "query_daily", fake_query)

    def test_real_window_flags_exactly_one(self, monkeypatch):
        self._patch(monkeypatch, STRESS_14D)
        r = api.get_health_outliers(metric="restStressPercentage", days=14)
        assert r.point_count == 14
        assert len(r.outliers) == 1
        assert r.outliers[0].value == 74.91
        assert r.outliers[0].modified_z_score == pytest.approx(3.553, abs=1e-3)

    def test_constant_series_graceful(self, monkeypatch):
        self._patch(monkeypatch, [8.8] * 25)
        r = api.get_health_outliers(metric="VO2_max_value", days=365)
        assert r.mad == 0.0
        assert r.outliers == []
        assert "no variance" in r.data_quality_note

    def test_too_few_points_422(self, monkeypatch):
        self._patch(monkeypatch, [42.7, 43.3])
        with pytest.raises(Exception) as exc_info:
            api.get_health_outliers(metric="VO2_max_value", days=7)
        assert getattr(exc_info.value, "status_code", None) == 422


class TestHealthCorrelationEndpoint:
    def _patch_pair(self, monkeypatch, values_a, values_b):
        def fake_query(metric, measurement, days, offset_days=0):
            source = values_a if metric == "sleepScore" else values_b
            return _points(sorted(source.items()))

        monkeypatch.setattr(api.data, "query_daily", fake_query)

    def test_identical_metrics_422(self):
        with pytest.raises(Exception) as exc_info:
            api.get_health_correlation(metric_a="sleepScore", metric_b="sleepScore", days=30, max_lag_days=0)
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_lag_search_finds_stronger_lag(self, monkeypatch):
        # b perfectly tracks a two days later; same-day is noise.
        dates = [f"2026-06-{d:02d}" for d in range(1, 15)]
        base = [3.0, 1.0, 4.0, 1.0, 5.0, 9.0, 2.0, 6.0, 5.0, 3.0, 5.0, 8.0, 9.0, 7.0]
        values_a = dict(zip(dates, base))
        values_b = {
            (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d"): v
            for d, v in values_a.items()
        }
        self._patch_pair(monkeypatch, values_a, values_b)
        r = api.get_health_correlation(
            metric_a="sleepScore", metric_b="restingHeartRate", days=30, max_lag_days=3
        )
        assert r.best_lag_days == 2
        assert r.best_lag_correlation_coefficient == pytest.approx(1.0)
        assert r.best_lag_is_conclusive is True
        assert r.lags_tested == 7
        assert r.direction == "inconclusive"  # same-day is noise

    def test_best_of_many_lags_on_noise_is_not_conclusive(self, monkeypatch):
        rng = random.Random(3)
        dates = _recent_dates(30)
        self._patch_pair(monkeypatch, {d: rng.gauss(0, 1) for d in dates}, {d: rng.gauss(0, 1) for d in dates})
        r = api.get_health_correlation(metric_a="sleepScore", metric_b="restingHeartRate", days=30, max_lag_days=14)
        assert abs(r.best_lag_correlation_coefficient) > 0.3  # looks like a finding
        assert r.best_lag_is_conclusive is False

    def test_todays_partial_steps_are_left_out(self, monkeypatch):
        dates = _recent_dates(10)
        self._patch_pair(monkeypatch, dict(zip(dates, range(10))), dict(zip(dates, range(10))))
        r = api.get_health_correlation(metric_a="sleepScore", metric_b="totalSteps", days=30, max_lag_days=0)
        assert r.matched_point_count == 9
        assert (r.direction, r.is_conclusive) == ("positive", True)

    def test_no_lag_param_leaves_lag_fields_none(self, monkeypatch):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]
        values_a = {d: float(i) for i, d in enumerate(dates)}
        values_b = {d: float(i * 2 + 1) for i, d in enumerate(dates)}
        self._patch_pair(monkeypatch, values_a, values_b)
        r = api.get_health_correlation(
            metric_a="sleepScore", metric_b="restingHeartRate", days=30, max_lag_days=0
        )
        assert r.best_lag_days is None
        assert r.best_lag_correlation_coefficient is None


class TestAnnotations:
    def test_escape_influx_string_field(self):
        assert api.db.escape_influx_string_field('say "hi"') == 'say \\"hi\\"'
        assert api.db.escape_influx_string_field("back\\slash") == "back\\\\slash"
        assert api.db.escape_influx_string_field("plain") == "plain"

    def test_empty_text_422(self):
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="   ", date=None))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_bad_date_422(self):
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="note", date="July 1st"))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_too_long_422(self):
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="x" * 501, date=None))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_historical_date_anchored_at_noon(self, monkeypatch):
        written = {}

        def fake_post(url, params=None, data=None, timeout=None):
            written["line"] = data

            class _Resp:
                def raise_for_status(self):
                    pass

            return _Resp()

        monkeypatch.setattr(api.requests, "post", fake_post)
        r = api.create_annotation(api.AnnotationRequest(text="started med", date="2026-07-01"))
        assert r.success
        assert r.timestamp.startswith("2026-07-01T12:00:00")
        assert written["line"].startswith('HealthAnnotations text="started med" ')

    def test_same_day_annotations_get_distinct_timestamps(self, monkeypatch):
        # InfluxDB overwrites points with an identical timestamp, so two
        # notes for the same date must not both land on exactly noon.
        lines = []

        def fake_post(url, params=None, data=None, timeout=None):
            lines.append(data)

            class _Resp:
                def raise_for_status(self):
                    pass

            return _Resp()

        ticks = iter([111_000, 222_000])
        monkeypatch.setattr(api.time, "time_ns", lambda: next(ticks))
        monkeypatch.setattr(api.requests, "post", fake_post)
        api.create_annotation(api.AnnotationRequest(text="a", date="2026-07-01"))
        api.create_annotation(api.AnnotationRequest(text="b", date="2026-07-01"))
        ts = [int(line.rsplit(" ", 1)[1]) for line in lines]
        assert ts[0] != ts[1]
        noon_ns = int(datetime(2026, 7, 1, 12, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        assert all(noon_ns <= t < noon_ns + 1_000_000_000 for t in ts)

    def test_influxdb_down_502(self, monkeypatch):
        # Explicit failure injection - conftest's requests stub is only a
        # fallback (setdefault), so if the real requests package is already
        # imported (pytest plugins do this) an unpatched call would hit the
        # real network instead of failing.
        def fake_post(*_args, **_kwargs):
            raise api.requests.RequestException("influxdb unreachable")

        monkeypatch.setattr(api.requests, "post", fake_post)
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="note", date=None))
        assert getattr(exc_info.value, "status_code", None) == 502


class TestTieBreaking:
    def test_max_prefers_most_recent_date_on_tie(self, monkeypatch):
        # Two dates tie at 53; the most recent one must win.
        dates = _recent_dates(9)
        values = [53.0, 50.0, 49.0, 51.0, 53.0, 48.0, 50.0, 49.0, 47.0]
        points = _points(list(zip(dates, values)))

        def fake_query(metric, measurement, days, offset_days=0):
            return points

        monkeypatch.setattr(api.data, "query_daily", fake_query)
        r = api.build_health_metric_response("restingHeartRate", 9)
        assert r.max.value == 53.0
        assert r.max.date == dates[4]  # most recent tied date, not dates[0]


class TestBaselineDeviationGappedBaseline:
    def test_baseline_ends_14_days_before_recent(self):
        dates = _recent_dates(44)
        points = _points([(d, float(i)) for i, d in enumerate(dates)])
        baseline = api.readiness._gapped_baseline(points, dates[-2])
        # 28 baseline days, then 14 gap days, then the 2 tested days
        assert baseline == [float(i) for i in range(0, 28)]

    def test_slow_rise_inside_gap_still_flags(self, monkeypatch):
        dates = _recent_dates(44)
        values = [50.0 + (i % 3) for i in range(28)] + [50.0 + i for i in range(14)] + [60.0, 61.0]
        pts = _points(list(zip(dates, values)))
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: pts)
        r = api.get_health_baseline_deviation()
        # The 14-day ramp is excluded from the baseline, so the last 2 days
        # stand out; an adjacent baseline would have absorbed the ramp.
        assert r.flagged is True
        assert r.baseline_days == 28


class TestDrift:
    def test_two_signals_worse(self, monkeypatch):
        dates = _recent_dates(67)

        def series(base, recent):
            return _points([(d, (base + (i % 2)) if i < 60 else recent) for i, d in enumerate(dates)])

        data = {
            "restingHeartRate": series(50.0, 56.0),       # up = worse
            "avgOvernightHrv": series(50.0, 50.5),        # no difference
            "sleepScore": series(80.0, 70.0),             # down = worse
            "totalSteps": series(8000.0, 9000.0),         # up = better
            "averageRespirationValue": series(12.0, 12.5),
        }
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: data[m])
        r = api.get_health_drift()
        by = {s.metric: s.direction for s in r.signals}
        assert by["restingHeartRate"] == "worse"
        assert by["sleepScore"] == "worse"
        assert by["totalSteps"] == "better"
        # 7 days can't rule out a half-SD shift, so this isn't "stable".
        assert by["avgOvernightHrv"] == "inconclusive"
        rhr = next(s for s in r.signals if s.metric == "restingHeartRate")
        assert 0 < rhr.shift_sd_ci95_low < rhr.shift_sd < rhr.shift_sd_ci95_high
        assert r.worsening_count == 2 and r.multi_signal_worsening is True

    def test_insufficient_baseline(self, monkeypatch):
        dates = _recent_dates(10)
        pts = _points([(d, 50.0) for d in dates])
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: pts)
        r = api.get_health_drift()
        assert all(s.direction == "insufficient_data" for s in r.signals)
        assert r.multi_signal_worsening is False


class TestPartialTodaySteps:
    def test_today_partial_steps_ignored_by_drift(self, monkeypatch):
        dates = _recent_dates(68)  # last entry is today
        steps = [8000.0 + (i % 2) * 400 for i in range(67)] + [600.0]  # today: 8 a.m. partial
        flat = _points([(d, 50.0 + (i % 2)) for i, d in enumerate(dates)])
        data = {m: flat for m in api.DRIFT_SIGNALS}
        data["totalSteps"] = _points(list(zip(dates, steps)))
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: data[m])
        r = api.get_health_drift()
        s = next(x for x in r.signals if x.metric == "totalSteps")
        assert s.direction == "inconclusive"
        assert abs(s.shift_sd) < 0.5  # far below -0.5 if today's 600 were counted
        assert s.recent_points == 7

    def test_today_partial_steps_ignored_by_deviation_corroboration(self, monkeypatch):
        dates = _recent_dates(44)
        steps = [8000.0 + (i % 2) * 400 for i in range(43)] + [600.0]
        pts = _points(list(zip(dates, steps)))
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: pts)
        assert api.readiness._corroborating("totalSteps", dates[-2:], 44, -1) is False


class TestReadiness:
    def test_wrist_hrv_at_half_weight(self, monkeypatch):
        dates = _recent_dates(31)
        series = {
            "restingHeartRate": _points([(d, 50.0 + (i % 3)) for i, d in enumerate(dates)]),
            "avgOvernightHrv": _points([(d, 50.0 + (i % 5)) for i, d in enumerate(dates)]),
            "sleepScore": _points([(d, 70.0 + (i % 4)) for i, d in enumerate(dates)]),
        }
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: series[m])
        r = api.get_health_readiness()
        assert r.hrv_weight == 0.5
        expected = (r.resting_hr_z_score + r.sleep_score_z_score + 0.5 * r.hrv_z_score) / 2.5
        assert r.readiness_z_score == pytest.approx(expected, abs=0.002)



class TestLifestyleEffects:
    """db.daily_mean / distinct_tag_values and query_daily stubbed."""

    def _patch(self, monkeypatch, journal, sleep):
        # journal: {behavior: {date: (status, value)}}; sleep: {date: score}
        def fake_distinct(measurements, tag, since=None, tags=None):
            assert measurements == ["LifestyleJournal"] and tag == "behavior"
            return list(journal)

        def fake_daily_mean(measurement, field, days, offset_days, bucket_tz, tags=None):
            assert measurement == "LifestyleJournal"
            # Journal points sit at UTC midnight of the logged date, so they
            # must be bucketed by UTC day, never the local zone.
            assert bucket_tz == "UTC"
            rows = journal[tags["behavior"]]
            index = 0 if field == "status" else 1
            return sorted((d, float(v[index])) for d, v in rows.items())

        def fake_query(metric, measurement, days, offset_days=0):
            return _points(sorted(sleep.items()))

        monkeypatch.setattr(api.db, "distinct_tag_values", fake_distinct)
        monkeypatch.setattr(api.db, "daily_mean", fake_daily_mean)
        monkeypatch.setattr(api.data, "query_daily", fake_query)

    def test_journal_is_bucketed_by_utc_day(self):
        assert "LifestyleJournal" in api.UTC_MIDNIGHT_MEASUREMENTS

    def test_lag_compares_the_next_night(self, monkeypatch):
        dates = _recent_dates(24)
        journal = {"Alcohol": {}}
        sleep = {}
        for i, d in enumerate(dates[:-1]):
            drank = i % 2 == 0
            journal["Alcohol"][d] = (1, 2) if drank else (0, 0)
            # The night after a drink scores 60, other nights ~80.
            sleep[dates[i + 1]] = 60.0 if drank else 80.0 + (i % 3)
        self._patch(monkeypatch, journal, sleep)
        r = api.get_health_lifestyle_effects(days=30, lag_days=1, outcome_metric="sleepScore")
        b = r.behaviors[0]
        assert (b.yes_days, b.no_days, b.mean_amount_on_yes_days) == (12, 11, 2.0)
        o = b.outcomes[0]
        assert o.yes_mean == 60.0
        assert o.direction == "lower_after_yes"
        assert o.low_confidence is False

    def test_many_behaviours_are_corrected_for_luck(self, monkeypatch):
        # Ten journals of 20 behaviours that have no effect at all.
        uncorrected = reported = 0
        for seed in range(10):
            rng = random.Random(seed)
            dates = _recent_dates(80)
            journal = {f"b{k}": {d: (rng.random() < 0.5, 0) for d in dates[:-1]} for k in range(20)}
            self._patch(monkeypatch, journal, {d: rng.gauss(75, 5) for d in dates})
            r = api.get_health_lifestyle_effects(days=90, lag_days=1, outcome_metric="sleepScore")
            outcomes = [b.outcomes[0] for b in r.behaviors]
            uncorrected += sum(o.difference_ci95_low > 0 or o.difference_ci95_high < 0 for o in outcomes)
            reported += sum(o.direction in ("higher_after_yes", "lower_after_yes") for o in outcomes)
        assert uncorrected >= 5  # about 5% of 200 look real by luck
        assert reported <= 1

    def test_unlogged_days_are_in_neither_group(self, monkeypatch):
        dates = _recent_dates(30)
        journal = {"Caffeine": {dates[0]: (1, 1), dates[2]: (0, 0)}}
        sleep = {d: 70.0 for d in dates}
        self._patch(monkeypatch, journal, sleep)
        b = api.get_health_lifestyle_effects(days=30, lag_days=1, outcome_metric="sleepScore").behaviors[0]
        assert (b.yes_days, b.no_days) == (1, 1)
        assert b.analyzable is False
        assert b.outcomes[0].direction == "not_enough_days"
        assert "Only 1 'yes' and 1 'no'" in b.note

    def test_never_yes_is_explained(self, monkeypatch):
        dates = _recent_dates(20)
        self._patch(monkeypatch, {"Fasting": {d: (0, 0) for d in dates}}, {d: 70.0 for d in dates})
        b = api.get_health_lifestyle_effects(days=30, lag_days=1, outcome_metric="sleepScore").behaviors[0]
        assert b.yes_days == 0 and b.analyzable is False
        assert "Never logged 'yes'" in b.note

    def test_small_groups_are_low_confidence(self, monkeypatch):
        dates = _recent_dates(12)
        journal = {"Caffeine": {d: ((1, 2) if i < 4 else (0, 0)) for i, d in enumerate(dates[:-1])}}
        sleep = {d: 70.0 + i for i, d in enumerate(dates)}
        self._patch(monkeypatch, journal, sleep)
        b = api.get_health_lifestyle_effects(days=30, lag_days=1, outcome_metric="sleepScore").behaviors[0]
        assert b.analyzable is True
        assert b.outcomes[0].low_confidence is True
        assert "treat as a hint" in b.note

    def test_no_journal_raises_404(self, monkeypatch):
        self._patch(monkeypatch, {}, {})
        with pytest.raises(Exception) as exc_info:
            api.get_health_lifestyle_effects(days=30, lag_days=1, outcome_metric=None)
        assert getattr(exc_info.value, "status_code", None) == 404


class TestAnnotationEndDate:
    def test_end_date_is_stored_and_returned(self, monkeypatch):
        written = []
        monkeypatch.setattr(api.db, "write_annotation", lambda ts, text, end=None: written.append((text, end)))
        r = api.create_annotation(api.AnnotationRequest(text="break", date="2026-12-19", end_date="2027-01-03"))
        assert r.end_date == "2027-01-03"
        assert written == [("break", "2027-01-03")]

    def test_end_date_needs_a_start_date(self):
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="break", end_date="2027-01-03"))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_end_date_before_date_is_rejected(self):
        with pytest.raises(Exception) as exc_info:
            api.create_annotation(api.AnnotationRequest(text="break", date="2027-01-03", end_date="2026-12-19"))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_list_includes_end_date(self, monkeypatch):
        monkeypatch.setattr(api.db, "list_annotations", lambda since: [
            ("2026-12-19T12:00:00Z", "break", "2027-01-03"), ("2026-12-20T12:00:00Z", "note", None)])
        a = api.list_annotations(days=30).annotations
        assert a[0] == {"id": "1797681600000000000", "timestamp": "2026-12-19T12:00:00Z", "date": "2026-12-19", "text": "break",
                        "end_date": "2027-01-03"}
        assert a[1]["end_date"] is None


class TestPeriodComparison:
    def _patch(self, monkeypatch, values_by_date, notes=()):
        monkeypatch.setattr(api.data, "query_daily", lambda m, meas, days, offset_days=0: _points(
            sorted(values_by_date.get(m, {}).items())))
        monkeypatch.setattr(api.db, "list_annotations", lambda since: list(notes))

    def test_finished_period_lower_sleep(self, monkeypatch):
        dates = _recent_dates(40, end_days_ago=5)
        baseline, period = dates[:28], dates[28:]  # 28 baseline days, 12 period days
        sleep = {d: 75.0 + (i % 3) for i, d in enumerate(baseline)}
        sleep.update({d: 65.0 + (i % 3) for i, d in enumerate(period)})
        self._patch(monkeypatch, {"sleepScore": sleep},
                    notes=[(period[0] + "T12:00:00Z", "holiday", period[-1])])
        r = api.get_health_period_comparison(start_date=period[0], end_date=period[-1], baseline_days=28,
                                             metric="sleepScore")
        m = r.metrics[0]
        assert (m.period_day_count, m.baseline_day_count) == (12, 28)
        assert m.direction == "lower_during_period"
        assert m.low_confidence is False
        assert r.is_ongoing is False
        assert r.annotations == [{"date": period[0], "text": "holiday", "end_date": period[-1]}]

    def test_no_meaningful_difference(self, monkeypatch):
        dates = _recent_dates(40, end_days_ago=5)
        sleep = {d: 70.0 + (i % 5) for i, d in enumerate(dates)}
        self._patch(monkeypatch, {"sleepScore": sleep})
        r = api.get_health_period_comparison(start_date=dates[28], end_date=dates[-1], baseline_days=28,
                                             metric="sleepScore")
        # 12 days against 28 can't rule out a difference of half an SD...
        assert r.metrics[0].direction == "inconclusive"
        # ...but 90 against 90 can.
        dates = _recent_dates(180, end_days_ago=5)
        self._patch(monkeypatch, {"sleepScore": {d: 70.0 + (i % 5) for i, d in enumerate(dates)}})
        r = api.get_health_period_comparison(start_date=dates[90], end_date=dates[-1], baseline_days=90,
                                             metric="sleepScore")
        assert r.metrics[0].direction == "no_meaningful_difference"

    def test_ongoing_period_needs_days(self, monkeypatch):
        dates = _recent_dates(30)
        self._patch(monkeypatch, {"sleepScore": {d: 70.0 + (i % 4) for i, d in enumerate(dates)}})
        r = api.get_health_period_comparison(start_date=dates[-1], end_date=None, baseline_days=28,
                                             metric="sleepScore")
        assert r.is_ongoing is True
        assert r.days_elapsed == 1
        assert r.metrics[0].direction == "not_enough_days"
        assert "still under way" in r.note

    def test_todays_partial_steps_are_left_out(self, monkeypatch):
        dates = _recent_dates(40)
        steps = {d: 9000.0 + 100 * (i % 4) for i, d in enumerate(dates)}
        steps[dates[-1]] = 1200.0  # today's running total
        self._patch(monkeypatch, {"totalSteps": steps})
        r = api.get_health_period_comparison(start_date=dates[28], end_date=None, baseline_days=28,
                                             metric="totalSteps")
        m = r.metrics[0]
        assert m.period_day_count == 11
        assert m.period_mean > 9000

    def test_bad_dates_are_422(self, monkeypatch):
        self._patch(monkeypatch, {})
        for start, end in (("2026-13-01", None), ("2026-12-10", "2026-12-01"), ("2999-01-01", None)):
            with pytest.raises(Exception) as exc_info:
                api.get_health_period_comparison(start_date=start, end_date=end, baseline_days=28, metric=None)
            assert getattr(exc_info.value, "status_code", None) == 422
