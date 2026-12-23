"""Weight goal: targets, calories burned, and the rules about losing."""

import json
import random
import types
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import load_api_module

api = load_api_module()

import weight_goal as g  # noqa: E402 - on the path once api is loaded

TODAY = date(2026, 12, 22)
GOAL = {"kind": "gain", "rate": 0.25, "target_lb": None, "sex": "male", "birth_year": 1990, "height_in": 70.0,
        "activity": "low", "trains": True}


def ago(n):
    return TODAY - timedelta(days=n)


def history(burned, eaten, days=42, start=160.0, noise=0.0, seed=1):
    rng, lb, scale, food = random.Random(seed), start, [], {}
    for n in range(days, 0, -1):
        food[ago(n)] = eaten
        lb += (eaten - burned) / g.KCAL_PER_KG / g.KG
        scale.append((ago(n), lb + rng.gauss(0, noise)))
    return scale, food


def test_resting_rate_matches_the_published_equation():
    # 70 kg, 175 cm, 30 years: 10*70 + 6.25*175 - 5*30 + 5 (or - 161)
    assert g.resting(70 / g.KG, 175 / 2.54, 30, "male") == pytest.approx(1648.75)
    assert g.resting(70 / g.KG, 175 / 2.54, 30, "female") == pytest.approx(1482.75)


def test_one_weight_gives_a_first_estimate_and_says_it_is_one():
    p = g.plan(GOAL, [(TODAY, 160.0)], {}, TODAY)
    assert p["burn_from"] == "an equation" and not p["learning"]["ready"] and p["progress"] is None
    assert p["calories"] - p["burn"] == pytest.approx(160 * .0025 * g.KG * 7700 / 7, abs=10)
    assert p["burn_low"] < p["burn"] * .85 and p["burn_high"] > p["burn"] * 1.15
    assert p["protein_g"] == round(1.6 * 160 * g.KG)


def test_old_weights_give_no_targets():
    assert g.plan(GOAL, [(ago(31), 160.0)], {}, TODAY) == {"status": "needs_weight"}
    assert g.current([(ago(20), 150.0), (ago(3), 160.0), (ago(1), 162.0)], TODAY) == 161


def test_burn_is_found_from_every_weigh_in():
    scale, food = history(burned=2900, eaten=3100)
    seen = g.observed(scale, food, TODAY)
    assert seen["ready"] and seen["kcal"] == pytest.approx(2900, abs=1)
    # One odd last weigh-in moves first-to-last by hundreds; the regression barely.
    scale[-1] = (scale[-1][0], scale[-1][1] + 4)
    assert g.observed(scale, food, TODAY)["kcal"] == pytest.approx(2900, abs=100)


def test_not_ready_until_food_and_weight_cover_the_same_month():
    scale, food = history(2900, 3100)
    assert not g.observed(scale[-20:], food, TODAY)["ready"]
    assert not g.observed(scale, dict(list(food.items())[-20:]), TODAY)["ready"]
    assert not g.observed(scale[::5], food, TODAY)["ready"]
    assert not g.observed(scale, dict(list(food.items())[::4]), TODAY)["ready"]
    assert not g.observed([], {}, TODAY)["ready"]
    # Today is still being eaten.
    assert g.observed(scale, {**food, TODAY: 100.0}, TODAY)["kcal"] == pytest.approx(2900, abs=1)


def test_the_likely_range_holds_the_truth():
    hits = 0
    for seed in range(200):
        rng = random.Random(seed)
        burned = g.resting(160, 70, 36, "male") * g.ACTIVITY["low"] * rng.gauss(1, g.PRIOR_SD)
        scale, food = history(burned, burned + 200, noise=2.0, seed=seed)
        b = g.burn(GOAL, 160, g.observed(scale, food, TODAY), TODAY)
        hits += b["low"] <= burned <= b["high"]
    assert hits >= 184


@pytest.mark.parametrize("low,high,kind,want,said", [
    (.3, 1.0, "gain", .7, "on_track"), (-.4, 1.0, "gain", .7, "unclear"), (-1.0, -.1, "gain", .7, "wrong_way"),
    (-.2, .2, "gain", .7, "too_slow"), (1.2, 2.0, "gain", .7, "too_fast"), (-1.0, -.3, "lose", -.7, "on_track"),
    (.1, .8, "lose", -.7, "wrong_way"), (-.3, .3, "maintain", 0, "holding"), (-.9, .3, "maintain", 0, "unclear"),
    (.1, .9, "maintain", 0, "gaining")])
def test_progress(low, high, kind, want, said):
    assert g.progress(kind, want, {"ready": True, "low": low, "high": high}) == said


class TestSafety:
    lose = {**GOAL, "kind": "lose", "rate": 0.5}

    def test_no_losing_at_or_under_a_healthy_weight(self):
        with pytest.raises(ValueError, match="healthy weight"):
            g.check(self.lose, 125.0, TODAY)
        g.check(self.lose, 180.0, TODAY)
        with pytest.raises(ValueError, match="at least 129 lb"):
            g.check({**self.lose, "target_lb": 120.0}, 180.0, TODAY)

    def test_a_loss_goal_stops_itself_there(self):
        p = g.plan(self.lose, [(TODAY, 128.0)], {}, TODAY)
        assert p["status"] == "stopped" and p["calories"] == p["burn"] and p["underweight"]

    def test_calories_never_go_under_the_floor(self):
        small = {**self.lose, "sex": "female", "height_in": 60.0, "birth_year": 1950, "rate": 0.7}
        p = g.plan(small, [(TODAY, 110.0)], {}, TODAY)
        assert p["at_floor"] and p["calories"] == 1200

    @pytest.mark.parametrize("change", [
        {"rate": 1.0}, {"birth_year": 2010}, {"height_in": 20.0}, {"target_lb": 150.0}, {"kind": "bulk"}])
    def test_refuses(self, change):
        with pytest.raises(ValueError):
            g.check({**GOAL, **change}, 160.0, TODAY)

    def test_reaching_the_goal_weight_holds_there(self):
        p = g.plan({**GOAL, "target_lb": 165.0}, [(TODAY, 166.0)], {}, TODAY)
        assert p["status"] == "reached" and p["calories"] == p["burn"] and p["weeks_left"] is None
        assert g.plan({**GOAL, "target_lb": 164.0}, [(TODAY, 160.0)], {}, TODAY)["weeks_left"] == 10


def worn(total, active, n=28):
    return [{"day": ago(i), "kcal": total + (i % 3 - 1) * 90, "active": active} for i in range(1, n + 1)]


def test_the_watch_replaces_the_activity_guess():
    rows = worn(2370, 320) + [{"day": TODAY, "kcal": 1300.0, "active": 36.0}]
    w = g.watch(rows, TODAY)
    assert w["ready"] and w["usual"] == pytest.approx(2370, abs=5) and w["usual_active"] == 320
    assert w["days"][-1] == {"date": TODAY.isoformat(), "kcal": 1300, "active": 36} and len(w["days"]) == 8
    p = g.plan({**GOAL, "activity": "very"}, [(TODAY, 160.0)], {}, TODAY, None, w)
    assert p["burn_from"] == "your watch" and p["burn"] == pytest.approx(2370, abs=10)
    assert p["burn_low"] < 1700 and p["burn_high"] > 3000
    assert g.plan(GOAL, [(TODAY, 160.0)], {}, TODAY, 1500, w)["burn"] == 1820  # a measured resting number wins


def test_a_watch_worn_too_little_is_not_used():
    w = g.watch(worn(2370, 320, 10), TODAY)
    assert not w["ready"] and w["usual"] is None and w["week"]
    assert g.plan(GOAL, [(TODAY, 160.0)], {}, TODAY, None, w)["burn_from"] == "an equation"


def test_own_data_still_corrects_the_watch():
    scale, food = history(2100, 2300, noise=0.5)
    p = g.plan(GOAL, scale, food, TODAY, None, g.watch(worn(2800, 500), TODAY))
    assert p["burn_from"] == "your food and weight" and abs(p["burn"] - 2100) < 250


class TestCaloriesBurned:
    def fake(self, monkeypatch, days=29):
        monkeypatch.setattr(api.data, "local_today", lambda: TODAY)
        values = {"activeKilocalories": 300.0, "bmrKilocalories": 2000.0}
        monkeypatch.setattr(api.db, "daily_mean", lambda m, f, *a: [
            (ago(i).isoformat(), values[f] + (500 if i == 2 and f == "activeKilocalories" else 0)) for i in range(days)])

    def test_each_day_against_the_usual_one(self, monkeypatch):
        self.fake(monkeypatch)
        got = api.get_health_calories_burned()
        assert got.ready and got.usual == round(2300 + 500 / 28) and got.usual_active == round(300 + 500 / 28)
        by = {d.date: d for d in got.days}
        assert by[ago(2).isoformat()].vs_usual == 2800 - got.usual
        assert by[TODAY.isoformat()].vs_usual is None  # still counting

    def test_no_usual_from_a_few_days(self, monkeypatch):
        self.fake(monkeypatch, days=6)
        got = api.get_health_calories_burned()
        assert not got.ready and got.usual is None and got.days[0].vs_usual is None and "no usual" in got.note


def ns(*a):
    return int(datetime(*a, tzinfo=timezone.utc).timestamp()) * 10**9


def test_sleep_night_takes_the_most_complete_row_and_survives_missing_columns(monkeypatch):
    end = ns(2026, 12, 22, 12, 0)
    night = {"sleepScore": 63.0, "sleepTimeSeconds": 3600.0, "deepSleepSeconds": 600.0, "lightSleepSeconds": 2000.0,
             "remSleepSeconds": 1000.0}

    def rows(measurement, columns, **k):
        if measurement == "SleepSummary" and "sleepScore" in columns:
            return [{"time_ns": end - 10**12, **night, "sleepScore": 50.0}, {"time_ns": end, **night}]
        if measurement == "SleepSummary":  # one column at a time; only this one exists
            return [{"time_ns": end, "awakeCount": 2}] if columns == ["awakeCount"] else []
        if measurement == "SleepIntraday":
            return [{"time_ns": end - 10**12, "SleepStageLevel": 2.0, "SleepStageSeconds": 900},
                    {"time_ns": end - 10**11, "SleepStageLevel": 1.0, "SleepStageSeconds": None}]
        assert k["start_ns"] == k["end_ns"] == ns(2026, 12, 22)
        return [{"time_ns": k["start_ns"], "parts": json.dumps({"rating": "fair", "parts": [], "need_minutes": 470})}]
    monkeypatch.setattr(api.db, "select_rows", rows)
    got = api.get_health_sleep_night()
    assert (got.date, got.sleepScore, got.awakeCount, got.avgSleepStress) == ("2026-12-22", 63.0, 2, None)
    assert [s.stage for s in got.stages] == ["rem"] and got.garmin["need_minutes"] == 470


@pytest.fixture
def scores(monkeypatch):
    import sys
    stored = {"SleepSummary": [], "SleepScoreParts": []}
    rr = types.ModuleType("rr_extractor")
    rr.app = types.SimpleNamespace(on_event=lambda _e: lambda fn: fn)
    asked = []
    garmin = {"dailySleepDTO": {"sleepNeed": {"actual": 470}, "sleepScores": {
        "overall": {"value": 63, "qualifierKey": "FAIR"}, "stress": {"qualifierKey": "GOOD", "optimalStart": 0, "optimalEnd": 15},
        "deepPercentage": {"value": 16, "qualifierKey": "GOOD", "optimalStart": 16, "optimalEnd": 33}}}}
    rr.get_garmin_client = lambda: types.SimpleNamespace(get_sleep_data=lambda d: asked.append(d) or garmin)
    monkeypatch.setitem(sys.modules, "rr_extractor", rr)
    monkeypatch.delitem(sys.modules, "sleep_scores", raising=False)
    import sleep_scores as module
    monkeypatch.setattr(module, "db", types.SimpleNamespace(
        select_rows=lambda m, columns, **k: stored[m],
        write_points=lambda m, points: stored[m].extend({"time_ns": t, **f} for t, _tags, f in points)))
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    yield module, stored, asked
    sys.modules.pop("sleep_scores", None)


class TestSleepParts:
    def test_each_night_is_asked_once_until_its_score_changes(self, scores):
        module, stored, asked = scores
        stored["SleepSummary"].append({"time_ns": ns(2026, 12, 22, 11, 47), "sleepScore": 63})
        module.run_once()
        module.run_once()
        assert asked == ["2026-12-22"]
        stored["SleepSummary"].append({"time_ns": ns(2026, 12, 22, 12, 40), "sleepScore": 66})
        module.run_once()
        assert asked == ["2026-12-22"] * 2
        kept = json.loads(stored["SleepScoreParts"][0]["parts"])
        assert kept["rating"] == "fair" and kept["need_minutes"] == 470
        assert [p["key"] for p in kept["parts"]] == ["deep", "stress"]

    def test_no_ratings(self, scores):
        assert scores[0].tidy({"dailySleepDTO": {"sleepScores": None}}) is None
