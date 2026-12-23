"""Blood-pressure logging and the chest-strap R-R analysis (morning HRV,
artifact correction, DFA alpha1)."""

import math
import random
from datetime import datetime, timedelta, timezone

import pytest

from conftest import load_api_module

api = load_api_module()


class TestOrthostaticCheck:
    """Golden values from a real logged pair: sitting 125/78 pulse 73,
    standing 118/76 pulse 88, 2 minutes apart -
    systolic dropped 7 mmHg, diastolic 2, pulse rose 15 bpm: below the
    hypotension thresholds (20 systolic / 10 diastolic) and the separate
    30 bpm pulse-rise threshold."""

    def _patch_query(self, monkeypatch, series_values):
        def fake_select(measurement, columns, tags=None, start_ns=None, end_ns=None, **_kw):
            assert measurement == "HeartVitalsManual" and columns == ["systolic", "diastolic", "pulse"]
            return [
                {"time_ns": t, "systolic": s, "diastolic": d, "pulse": p}
                for t, s, d, p in series_values
                if start_ns <= t <= end_ns
            ]

        monkeypatch.setattr(api.db, "select_rows", fake_select)

    def test_real_pair_no_flag(self, monkeypatch):
        sitting_ts = datetime(2026, 7, 7, 0, 40, 0, tzinfo=timezone.utc)
        standing_ts = datetime(2026, 7, 7, 0, 42, 0, tzinfo=timezone.utc)
        sitting_ns = int(sitting_ts.timestamp() * 1_000_000_000)

        self._patch_query(monkeypatch, [[sitting_ns, 125, 78, 73]])
        oc = api.compute_orthostatic_check("standing", 118, 76, 88, standing_ts)

        assert oc.paired_reading_found
        assert oc.minutes_apart == pytest.approx(2.0)
        assert oc.systolic_delta == pytest.approx(-7.0)
        assert oc.pulse_delta == pytest.approx(15.0)
        assert oc.is_orthostatic_hypotension is False

    def test_delta_sign_consistent_regardless_of_which_posture_triggers(self, monkeypatch):
        # Same real pair, but computed from the SITTING side instead of the
        # standing side - the delta convention (standing minus sitting)
        # must produce the identical sign/magnitude either way.
        standing_ts = datetime(2026, 7, 7, 0, 42, 0, tzinfo=timezone.utc)
        sitting_ts = datetime(2026, 7, 7, 0, 40, 0, tzinfo=timezone.utc)
        standing_ns = int(standing_ts.timestamp() * 1_000_000_000)

        self._patch_query(monkeypatch, [[standing_ns, 118, 76, 88]])
        oc = api.compute_orthostatic_check("sitting", 125, 78, 73, sitting_ts)

        assert oc.systolic_delta == pytest.approx(-7.0)
        assert oc.pulse_delta == pytest.approx(15.0)

    def test_systolic_drop_flags_hypotension(self, monkeypatch):
        sitting_ts = datetime(2026, 7, 7, 0, 0, 0, tzinfo=timezone.utc)
        standing_ts = datetime(2026, 7, 7, 0, 2, 0, tzinfo=timezone.utc)
        sitting_ns = int(sitting_ts.timestamp() * 1_000_000_000)

        self._patch_query(monkeypatch, [[sitting_ns, 120, 80, 72]])
        oc = api.compute_orthostatic_check("standing", 95, 75, 105, standing_ts)  # -25 systolic, +33 pulse
        assert oc.is_orthostatic_hypotension is True

    def _standing_after_sitting(self, monkeypatch, sitting, standing):
        sitting_ts = datetime(2026, 7, 7, 0, 0, 0, tzinfo=timezone.utc)
        self._patch_query(monkeypatch, [[int(sitting_ts.timestamp() * 1_000_000_000), *sitting]])
        return api.compute_orthostatic_check("standing", *standing, sitting_ts + timedelta(minutes=2))

    def test_pulse_rise_alone_is_not_hypotension(self, monkeypatch):
        # Blood pressure went UP; only the pulse crosses its threshold.
        oc = self._standing_after_sitting(monkeypatch, (120, 80, 60), (125, 82, 95))
        assert oc.is_orthostatic_hypotension is False
        assert oc.is_postural_pulse_rise is True

    def test_diastolic_drop_alone_flags_hypotension(self, monkeypatch):
        oc = self._standing_after_sitting(monkeypatch, (120, 80, 70), (112, 70, 78))
        assert oc.diastolic_delta == pytest.approx(-10.0)
        assert oc.is_orthostatic_hypotension is True
        assert oc.is_postural_pulse_rise is False

    def test_history_counts_the_two_findings_separately(self, monkeypatch):
        t0 = int(datetime(2026, 7, 7, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        rows = [
            {"time_ns": t0, "posture": "sitting", "systolic": 120, "diastolic": 80, "pulse": 60},
            {"time_ns": t0 + 120 * 10**9, "posture": "standing", "systolic": 125, "diastolic": 82, "pulse": 95},
        ]

        def fake_select(measurement, columns, tags=None, start_ns=None, end_ns=None, **_kw):
            return [r for r in rows if not tags or r["posture"] == tags["posture"]]

        monkeypatch.setattr(api.db, "select_rows", fake_select)
        h = api.get_heart_vitals_history(days=7)
        assert h.orthostatic_hypotension_flagged_count == 0
        assert h.postural_pulse_rise_flagged_count == 1

    def test_no_pair_within_window(self, monkeypatch):
        self._patch_query(monkeypatch, [])
        oc = api.compute_orthostatic_check("sitting", 120, 80, 72, datetime.now(timezone.utc))
        assert oc.paired_reading_found is False
        assert oc.is_orthostatic_hypotension is None
        assert "No standing reading" in oc.note

    def test_pair_outside_window_not_matched(self, monkeypatch):
        now = datetime.now(timezone.utc)
        sitting_ns = int((now - timedelta(minutes=40)).timestamp() * 1_000_000_000)
        self._patch_query(monkeypatch, [[sitting_ns, 120, 80, 70]])
        oc = api.compute_orthostatic_check("standing", 90, 60, 110, now)
        assert oc.paired_reading_found is False

    def test_database_down_means_no_pair(self, monkeypatch):
        def down(*_a, **_k):
            raise api.db.DatabaseError("query", RuntimeError("down"))

        monkeypatch.setattr(api.db, "select_rows", down)
        oc = api.compute_orthostatic_check("standing", 118, 76, 88, datetime.now(timezone.utc))
        assert oc.paired_reading_found is False


class TestHeartVitalsValidation:
    def test_diastolic_gte_systolic_422(self):
        with pytest.raises(Exception) as exc_info:
            api.log_heart_vitals(api.HeartVitalsRequest(posture="sitting", systolic=80, diastolic=120, pulse=70))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_negative_value_422(self):
        with pytest.raises(Exception) as exc_info:
            api.log_heart_vitals(api.HeartVitalsRequest(posture="sitting", systolic=-5, diastolic=80, pulse=70))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_zero_value_422(self):
        with pytest.raises(Exception) as exc_info:
            api.log_heart_vitals(api.HeartVitalsRequest(posture="sitting", systolic=120, diastolic=80, pulse=0))
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_bad_timestamp_422(self):
        with pytest.raises(Exception) as exc_info:
            api.log_heart_vitals(
                api.HeartVitalsRequest(posture="sitting", systolic=120, diastolic=80, pulse=70, timestamp="not a date")
            )
        assert getattr(exc_info.value, "status_code", None) == 422

    def test_valid_reading_writes_and_returns_success(self, monkeypatch):
        written = []
        monkeypatch.setattr(api.db, "write_points", lambda m, pts: written.append((m, pts)))
        monkeypatch.setattr(api.db, "select_rows", lambda *a, **k: [])  # no paired reading
        r = api.log_heart_vitals(api.HeartVitalsRequest(posture="sitting", systolic=125, diastolic=78, pulse=73))
        assert r.success
        assert r.orthostatic_check.paired_reading_found is False
        assert r.single_reading_category == "Elevated"
        [(measurement, [(ts_ns, tags, fields)])] = written
        assert measurement == "HeartVitalsManual" and tags == {"posture": "sitting"}
        assert fields == {"systolic": 125.0, "diastolic": 78.0, "pulse": 73.0}
        assert abs(ts_ns / 1e9 - datetime.now(timezone.utc).timestamp()) < 5


class TestDeleteHeartVitals:
    def _patch(self, monkeypatch, find_result, delete_calls):
        def fake_find(posture=None):
            return find_result

        def fake_delete(time_ns, posture):
            delete_calls.append((time_ns, posture))

        monkeypatch.setattr(api.vitals, "_find_most_recent_heart_vitals", fake_find)
        monkeypatch.setattr(api.vitals, "_delete_heart_vitals_point", fake_delete)

    def test_delete_last_no_readings_404(self, monkeypatch):
        self._patch(monkeypatch, None, [])
        with pytest.raises(Exception) as exc_info:
            api.delete_last_heart_vitals(posture="sitting")
        assert getattr(exc_info.value, "status_code", None) == 404

    def test_delete_last_echoes_deleted_values(self, monkeypatch):
        calls = []
        self._patch(
            monkeypatch,
            {"time_ns": 1751848800000000000, "posture": "sitting", "systolic": 130.0, "diastolic": 85.0, "pulse": 80.0},
            calls,
        )
        r = api.delete_last_heart_vitals(posture="sitting")
        assert r.success
        assert len(calls) == 1
        assert "130" in r.message and "85" in r.message and "80" in r.message

    def test_delete_pair_both_missing_404(self, monkeypatch):
        def fake_find(posture=None):
            return None

        monkeypatch.setattr(api.vitals, "_find_most_recent_heart_vitals", fake_find)
        with pytest.raises(Exception) as exc_info:
            api.delete_last_heart_vitals_pair()
        assert getattr(exc_info.value, "status_code", None) == 404

    def test_delete_pair_deletes_whichever_exist(self, monkeypatch):
        calls = []

        def fake_find(posture=None):
            if posture == "sitting":
                return {"time_ns": 1, "posture": "sitting", "systolic": 120.0, "diastolic": 80.0, "pulse": 72.0}
            return None  # no standing reading

        def fake_delete(time_ns, posture):
            calls.append((time_ns, posture))

        monkeypatch.setattr(api.vitals, "_find_most_recent_heart_vitals", fake_find)
        monkeypatch.setattr(api.vitals, "_delete_heart_vitals_point", fake_delete)

        r = api.delete_last_heart_vitals_pair()
        assert len(r.deleted) == 1
        assert r.deleted[0].posture == "sitting"
        assert len(calls) == 1

    @pytest.mark.parametrize("minutes_apart, expected", [
        (2, ["sitting", "standing"]),
        (90 * 24 * 60, ["standing"]),  # not one session: the old sitting reading stays
    ])
    def test_delete_pair_only_deletes_one_session(self, monkeypatch, minutes_apart, expected):
        now_ns = 1751848800000000000
        times = {"standing": now_ns, "sitting": now_ns - minutes_apart * 60 * 10**9}
        calls = []
        monkeypatch.setattr(api.vitals, "_find_most_recent_heart_vitals", lambda posture=None: {
            "time_ns": times[posture], "posture": posture, "systolic": 120.0, "diastolic": 80.0, "pulse": 72.0})
        monkeypatch.setattr(api.vitals, "_delete_heart_vitals_point", lambda t, posture: calls.append(posture))
        r = api.delete_last_heart_vitals_pair()
        assert calls == expected == [d.posture for d in r.deleted]

    def test_find_and_delete_use_exact_time(self, monkeypatch):
        deleted = []
        row = {"time_ns": 1751848800123456789, "posture": "standing", "systolic": 118.0, "diastolic": 76.0, "pulse": 88.0}
        monkeypatch.setattr(api.db, "select_rows", lambda *a, **k: [row] if k.get("tags") == {"posture": "standing"} else [])
        monkeypatch.setattr(api.db, "delete_point", lambda m, t, tags: deleted.append((m, t, tags)))
        r = api.delete_last_heart_vitals(posture="standing")
        assert deleted == [("HeartVitalsManual", 1751848800123456789, {"posture": "standing"})]
        assert r.deleted[0].timestamp.startswith("2025-07-07T00:40:00.12345")  # display only; the delete used the exact ns


class TestBPCategory2025:
    """2025 AHA/ACC guideline: same four categories; >180/>120 is now
    "Severe Hypertension" (it was "Hypertensive Crisis"). Callers may match
    these strings exactly, so changing one is a breaking change."""

    @pytest.mark.parametrize("sys_, dia, expected", [
        (118, 76, "Normal"),
        (125, 78, "Elevated"),
        (128, 85, "Stage 1 Hypertension"),  # diastolic decides
        (142, 70, "Stage 2 Hypertension"),
        (181, 100, "Severe Hypertension"),
        (150, 121, "Severe Hypertension"),
        (180, 120, "Stage 2 Hypertension"),  # boundary is strictly above
    ])
    def test_categories(self, sys_, dia, expected):
        assert api.classify_bp_category(sys_, dia) == expected


class TestRRArtifactCorrection:
    def test_isolated_artifact_replaced_with_local_median(self):
        rr = [0.5] * 40
        rr[20] = 1.0  # a missed beat looks like a doubled interval
        corrected, flags, longest = api.correct_rr_artifacts(rr)
        assert corrected[20] == 0.5
        assert flags.count(True) == 1 and flags[20]
        assert longest == 1
        assert rr[20] == 1.0  # input list untouched

    def test_normal_variation_left_alone(self):
        rr = [0.50, 0.52, 0.49, 0.51, 0.53, 0.50] * 10  # within +/-10%
        corrected, flags, _ = api.correct_rr_artifacts(rr)
        assert corrected == rr and not any(flags)


class TestDFAWindows:
    def _patch_rr(self, monkeypatch, rr):
        monkeypatch.setattr(api.beats, "_fetch_rr_series", lambda _aid: ("1", rr))
        monkeypatch.setattr(api.beats, "_lookup_activity_selector", lambda _aid: None)

    def test_white_noise_alpha1_near_half(self):
        import random
        rng = random.Random(1)
        rr = [0.5 + rng.gauss(0, 0.01) for _ in range(2000)]
        a, boxes = api.compute_dfa_alpha1(rr)
        assert boxes[0] == 4 and boxes[-1] == 16
        assert 0.35 < a < 0.65  # uncorrelated noise -> alpha ~0.5

    def test_single_dip_is_not_a_crossing(self, monkeypatch):
        rr = [0.5] * 3000
        self._patch_rr(monkeypatch, rr)

        windows = [
            api.DFAWindow(start_seconds=i * 30.0, end_seconds=i * 30.0 + 120, beats=240, mean_hr=120.0,
                          pct_beats_corrected=0.0, dfa_alpha1=a)
            for i, a in enumerate([1.1, 0.7, 1.0, 0.7, 0.7, 1.2])
        ]
        monkeypatch.setattr(api.beats, "_rolling_dfa_windows", lambda _rr, _f: windows)
        monkeypatch.setattr(api.beats, "compute_dfa_alpha1", lambda _rr: (1.0, [4]))
        r = api.get_health_dfa_alpha1(activity_id=1)
        assert r.vt1_marker_reached is False  # never 3 windows in a row
        assert r.lowest_window_alpha1 == 0.7

    def test_three_consecutive_windows_cross(self, monkeypatch):
        self._patch_rr(monkeypatch, [0.5] * 3000)
        windows = [
            api.DFAWindow(start_seconds=i * 30.0, end_seconds=i * 30.0 + 120, beats=240, mean_hr=hr,
                          pct_beats_corrected=0.0, dfa_alpha1=a)
            for i, (a, hr) in enumerate([(1.1, 110.0), (0.7, 130.0), (0.6, 132.0), (0.7, 134.0)])
        ]
        monkeypatch.setattr(api.beats, "_rolling_dfa_windows", lambda _rr, _f: windows)
        monkeypatch.setattr(api.beats, "compute_dfa_alpha1", lambda _rr: (1.0, [4]))
        r = api.get_health_dfa_alpha1(activity_id=1)
        assert r.vt1_marker_reached is True
        assert r.hr_at_first_vt1_crossing == 132.0  # mean of the 3 windows

    def test_rolling_windows_skip_heavily_corrected(self):
        rr = [0.5] * 1200  # 10 minutes
        flags = [False] * 1200
        for i in range(0, 60):  # 60 corrected beats inside the first 2 minutes (25%)
            flags[i] = True
        windows = api.beats._rolling_dfa_windows(rr, flags)
        assert windows[0].dfa_alpha1 is None and "corrected" in windows[0].skipped_reason
        assert len(windows) == 17  # (600 - 120) / 30 + 1


class TestCorrectionRun:
    def test_long_run_window_skipped(self):
        rr = [0.5] * 1200
        flags = [False] * 1200
        for i in range(30, 45):  # 15 consecutive corrected beats (6% of window would also trip pct)
            flags[i] = True
        windows = api.beats._rolling_dfa_windows(rr, flags)
        assert "in a row" in windows[0].skipped_reason


class TestMorningHrv:
    def test_rmssd_drops_first_minute(self):
        # first minute: wild alternation; afterwards a steady +/-20 ms alternation
        rr = [0.6, 1.0] * 40 + [0.98, 1.02] * 100
        rmssd, analysed, pct, reason = api.compute_morning_rmssd(rr)
        assert reason is None
        assert rmssd == pytest.approx(40.0, abs=0.5)  # |0.98-1.02| = 40 ms every beat
        assert analysed >= 60

    def test_too_short_skipped(self):
        rr = [1.0] * 100  # 100 s total -> only 40 s after the first minute
        rmssd, _, _, reason = api.compute_morning_rmssd(rr)
        assert rmssd is None and "without the first minute" in reason

    @staticmethod
    def breathing(swing, beats=260):
        """A calm heart: intervals rise and fall with each breath, a little unevenly."""
        rng = random.Random(4)
        return [1.04 + swing * math.sin(i * 1.45) + rng.gauss(0, 0.008) for i in range(beats)]

    def test_deep_breathing_is_not_misread(self):
        rr = self.breathing(0.13)
        assert sum(api.correct_rr_artifacts(rr)[1]) > 0.2 * len(rr)  # the exercise rule throws it out
        rmssd, _, pct, reason = api.compute_morning_rmssd(rr)
        assert reason is None and pct < 2 and rmssd > 100

    @pytest.mark.parametrize("swing", [0.01, 0.06, 0.13])
    def test_a_missed_extra_and_early_beat_are_left_out(self, swing):
        clean = self.breathing(swing)
        rr = list(clean)
        rr[200] += 0.25
        rr[201] -= 0.25  # late beat
        rr[150:151] = [0.4, rr[150] - 0.4]  # extra beat
        rr[100:102] = [rr[100] + rr[101]]  # missed beat
        want = api.compute_morning_rmssd(clean)[0]
        rmssd, _, pct, reason = api.compute_morning_rmssd(rr)
        assert reason is None and 0 < pct <= 5
        assert rmssd == pytest.approx(want, rel=0.08)

    def test_a_noisy_recording_is_skipped(self):
        rr = self.breathing(0.09)
        for i in range(70, 240, 9):
            rr[i] *= 1.9
        rmssd, _, pct, reason = api.compute_morning_rmssd(rr)
        assert rmssd is None and pct > 5 and "misread" in reason

    def test_a_disturbed_ending_does_not_count(self):
        rr = self.breathing(0.03)
        want = api.compute_morning_rmssd(rr)[0]
        assert api.compute_morning_rmssd(rr[:-6] + [0.5, 1.6, 0.4, 1.7, 0.3, 0.8])[0] == pytest.approx(want, rel=0.03)

    def test_filters_and_weekly_gate(self, monkeypatch):
        from datetime import datetime as dt, timedelta as td, timezone as tz
        from zoneinfo import ZoneInfo
        local = ZoneInfo(api.data.LOCAL_TZ)
        today = dt.now(local).replace(hour=7, minute=0, second=0, microsecond=0)
        acts = [
            ("1", (today - td(days=1)).astimezone(tz.utc), 240, 240.0),  # morning, 4 min, 60 bpm
            ("2", (today - td(days=1, hours=-1)).astimezone(tz.utc), 240, 240.0),  # same day, later -> ignored
            ("3", (today - td(days=2)).replace(hour=20).astimezone(tz.utc), 240, 240.0),  # evening -> excluded
            ("4", (today - td(days=3)).astimezone(tz.utc), 3600, 1800.0),  # 30 min walk -> excluded
            ("5", (today - td(days=4)).astimezone(tz.utc), 240, 240.0),
        ]
        monkeypatch.setattr(api.beats, "_rr_activity_summaries", lambda days: acts)
        monkeypatch.setattr(api.beats, "_fetch_rr_series", lambda aid: (str(aid), [0.98, 1.02] * 120))
        r = api.get_health_morning_hrv(days=30)
        assert [x.activity_id for x in r.readings] == ["5", "1"]
        assert r.last_7_days_count == 2 and r.weekly_sufficient is False
        assert r.ln_rmssd_7d_mean is None  # not reported below 3 readings


class TestRRStorage:
    def test_rr_series_for_one_activity(self, monkeypatch):
        calls = []

        def fake_series(measurement, field, **kw):
            calls.append((measurement, field, kw))
            return [(datetime(2026, 7, 13, tzinfo=timezone.utc), 0.81), (datetime(2026, 7, 13, tzinfo=timezone.utc), 0.79)]

        monkeypatch.setattr(api.db, "series", fake_series)
        assert api.beats._fetch_rr_series(42) == ("42", [0.81, 0.79])
        assert calls == [("HRV_RR_Intervals", "RRInterval", {"tag": ("ActivityID", "42")})]

    def test_defaults_to_latest_activity(self, monkeypatch):
        monkeypatch.setattr(api.db, "latest_tag_value", lambda m, f, t: "77")
        monkeypatch.setattr(api.db, "series", lambda m, f, tag=None: [(None, 0.8)] if tag == ("ActivityID", "77") else [])
        assert api.beats._fetch_rr_series(None) == ("77", [0.8])

    def test_no_data_404s(self, monkeypatch):
        monkeypatch.setattr(api.db, "latest_tag_value", lambda m, f, t: None)
        with pytest.raises(Exception) as exc_info:
            api.beats._fetch_rr_series(None)
        assert exc_info.value.status_code == 404
        monkeypatch.setattr(api.db, "series", lambda *a, **k: [])
        with pytest.raises(Exception) as exc_info:
            api.beats._fetch_rr_series(5)
        assert exc_info.value.status_code == 404 and "chest-strap" in exc_info.value.detail

    def test_activity_summaries_sorted_by_start(self, monkeypatch):
        late, early = datetime(2026, 12, 2, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc)
        monkeypatch.setattr(api.db, "tag_summaries", lambda *a: {"2": (late, 240, 240.0), "1": (early, 200, 230.0)})
        assert [a[0] for a in api.beats._rr_activity_summaries(30)] == ["1", "2"]


class TestHeartRateRecovery:
    def _run(self, monkeypatch, hr_by_second):
        t0 = datetime(2026, 7, 7, 12, tzinfo=timezone.utc)
        points = [(t0 + timedelta(seconds=s), float(v)) for s, v in hr_by_second]
        monkeypatch.setattr(api.db, "tag_value_exists", lambda *a: True)
        monkeypatch.setattr(api.db, "series", lambda *a, **k: points)
        return api.get_health_heart_rate_recovery(activity_id="1")

    def test_long_cooldown_is_measured_at_60s(self, monkeypatch):
        # 2 bpm lower after 60 s, 80 bpm lower 40 minutes later.
        r = self._run(monkeypatch, [(s, 180 - s / 30) for s in range(0, 2401)])
        assert r.hr_drop == pytest.approx(2.0)
        assert r.seconds_of_recovery_captured == 60 and r.is_full_60s_window

    def test_short_tail_is_partial(self, monkeypatch):
        r = self._run(monkeypatch, [(s, 180 - s) for s in range(0, 31)])
        assert (r.hr_drop, r.seconds_of_recovery_captured, r.is_full_60s_window) == (30.0, 30, False)

    def test_recovery_starts_at_the_end_of_a_peak_plateau(self, monkeypatch):
        r = self._run(monkeypatch, [(s, 180 if s <= 100 else 180 - (s - 100) / 2) for s in range(0, 200)])
        assert r.hr_drop == pytest.approx(30.0)

    def test_gap_after_peak_is_not_called_60s(self, monkeypatch):
        with pytest.raises(Exception) as exc_info:
            self._run(monkeypatch, [(0, 180), (5, 178), (300, 100)])
        assert getattr(exc_info.value, "status_code", None) == 422
