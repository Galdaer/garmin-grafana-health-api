"""Weight goal: gain, maintain or lose, and the calories and protein for it.

Pure functions, no I/O, in pounds and inches; statcheck/energy.py is the
endpoint. A general wellness tool for adults, not medical advice. Where the numbers come from:

- Starting calories: Mifflin-St Jeor resting rate (within 10% for about 87% of
  nonobese adults, Frankenfield 2013) times an activity level (FAO/WHO/UNU
  2004 bands). Both are guesses about one person, hence the wide range.
- With a watch, its last four weeks replace that guess, since it saw how much the
  wearer really moves. It's still a guess: reviews find Garmin's calories often off by
  more than 10%, either way (Evenson 2020; Fuller 2020), hence WATCH_SD.
- Correcting them: energy balance. What was eaten minus what the weight says was
  stored is what was burned. Hall 2011 (AJCN): daily weights for more than 28
  days are needed for a 95% range under 300 kcal/day, so nothing is corrected
  before MIN_SPAN. Every weigh-in counts (a regression), never first and last.
  Logging that runs steadily low cancels out: the target runs low with it.
- Rates: gain 0.25-0.5% of body weight a week (Iraki 2019); faster gain mostly
  adds fat (Helms 2023). Lose up to 0.7% a week (Garthe 2011: 0.7% kept or
  built lean mass, about 1% didn't).
- Protein: 1.6 g/kg with strength training (Morton 2018: no further gain in
  lean mass above it). Without training, the RDA of 0.8 g/kg.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from statistics import fmean, stdev
from typing import Callable, Optional

KG = 0.45359237
KINDS = ("gain", "maintain", "lose")
RATES = {"gain": (0.25, 0.5), "lose": (0.25, 0.5, 0.7), "maintain": (0.0,)}  # % of body weight a week
ACTIVITY = {"low": 1.55, "active": 1.85, "very": 2.2}  # middles of FAO's 1.40-1.69, 1.70-1.99, 2.00-2.40
KCAL_PER_KG = 7700.0  # of weight change; less for muscle, more for fat
KCAL_PER_KG_SD = 1500.0
PRIOR_SD = 0.11  # resting-rate error (~7%) and activity error (~8%) together
WATCH_SD = 0.15
WATCH_DAYS, WATCH_MIN = 28, 14
UNDERWEIGHT = 18.5
MIN_AGE = 19
FLOOR = {"male": 1500, "female": 1200}  # AHA/ACC/TOS 2013, for losing
FRESH_DAYS = 30  # an older weight can't set today's targets
WINDOW = 42
MIN_SPAN, MIN_WEIGHTS, MIN_FOOD = 28, 12, 14
TREND_DAYS, TREND_MIN, TREND_SPAN = 42, 8, 14


def age_on(today: date, birth_year: int) -> int:
    return today.year - birth_year


def bmi(lb: float, height_in: float) -> float:
    return lb * KG / (height_in * 0.0254) ** 2


def lb_at_bmi(value: float, height_in: float) -> float:
    return value * (height_in * 0.0254) ** 2 / KG


def resting(lb: float, height_in: float, age: int, sex: str) -> float:
    return 10 * lb * KG + 6.25 * height_in * 2.54 - 5 * age + (5 if sex == "male" else -161)


def daily(weighins: list[tuple[date, float]]) -> list[tuple[date, float]]:
    """One weight a day: the mean of that day's. A weight typed in and later
    imported from the scale then counts once."""
    by: dict[date, list[float]] = {}
    for d, lb in weighins:
        by.setdefault(d, []).append(lb)
    return [(d, fmean(by[d])) for d in sorted(by)]


def current(days: list[tuple[date, float]], today: date) -> Optional[float]:
    """The weight now: the mean of the last two weeks', since one weigh-in can
    be pounds off. With none that recent, the latest within a month."""
    recent = [lb for d, lb in days if 0 <= (today - d).days < 14]
    if recent:
        return fmean(recent)
    return days[-1][1] if days and (today - days[-1][0]).days <= FRESH_DAYS else None


def _t95(df: int) -> float:
    return 1.96 + 2.4 / df + 3.0 / df ** 2  # within 1% of Student's t from df 5


def slope(days: list[tuple[date, float]]) -> tuple[float, float]:
    """Pounds a day by least squares, and the half-width of its 95% range.
    Neighbouring days are alike, so the range is widened for that."""
    x = [float((d - days[0][0]).days) for d, _ in days]
    y = [lb for _, lb in days]
    mx, my = fmean(x), fmean(y)
    sxx = sum((a - mx) ** 2 for a in x)
    b = sum((a - mx) * (c - my) for a, c in zip(x, y)) / sxx
    left = [c - my - b * (a - mx) for a, c in zip(x, y)]
    ss = sum(e * e for e in left)
    r = sum(p * q for p, q in zip(left, left[1:])) / ss if ss else 0.0
    r = min(max(r, 0.0), 0.8)
    se = math.sqrt(ss / (len(x) - 2) / sxx * (1 + r) / (1 - r))
    return b, _t95(len(x) - 2) * se


def trend(days: list[tuple[date, float]], today: date) -> dict:
    """The last six weeks in pounds a week, or what is missing for it."""
    use = [(d, lb) for d, lb in days if 0 <= (today - d).days < TREND_DAYS]
    if len(use) < TREND_MIN or (use[-1][0] - use[0][0]).days < TREND_SPAN:
        return {"ready": False, "weighins": len(use), "weighins_needed": TREND_MIN}
    b, half = slope(use)
    return {"ready": True, "weighins": len(use), "lb_per_week": round(7 * b, 2),
            "low": round(7 * (b - half), 2), "high": round(7 * (b + half), 2)}


def progress(kind: str, want: float, t: dict) -> Optional[str]:
    """Is the scale doing what the goal asks? want: pounds a week, signed."""
    if not t["ready"]:
        return None
    if kind == "maintain":
        if t["low"] > 0:
            return "gaining"
        if t["high"] < 0:
            return "losing"
        return "holding" if max(-t["low"], t["high"]) <= 0.5 else "unclear"
    sign = 1 if kind == "gain" else -1
    low, high = sorted((sign * t["low"], sign * t["high"]))
    want = abs(want)
    if high < 0:
        return "wrong_way"
    if high < want / 2:
        return "too_slow"
    if low > want * 1.5:
        return "too_fast"
    return "on_track" if low > 0 else "unclear"


def observed(days: list[tuple[date, float]], intake: dict[date, float], today: date) -> dict:
    """What someone burns, from their own food and weight. Both have to cover the
    same stretch, so it starts where the later of the two starts."""
    first = today - timedelta(days=WINDOW)
    food = {d: k for d, k in intake.items() if first <= d < today}
    scale = [(d, lb) for d, lb in days if first <= d <= today]
    out: dict = {"ready": False, "weighins": len(scale), "weighins_needed": MIN_WEIGHTS,
                 "food_days": len(food), "food_days_needed": MIN_FOOD, "span": 0, "span_needed": MIN_SPAN}
    if not food or not scale:
        return out
    start, end = max(min(food), scale[0][0]), min(max(food), scale[-1][0])
    food = {d: k for d, k in food.items() if start <= d <= end}
    scale = [(d, lb) for d, lb in scale if start <= d <= end]
    span = (end - start).days + 1
    # The counts reported stay whole; what doesn't overlap yet still gets there.
    out.update(span=max(span, 0),
               food_days_needed=max(MIN_FOOD, math.ceil(max(span, MIN_SPAN) / 2)))
    if span < MIN_SPAN or len(scale) < MIN_WEIGHTS or len(food) < out["food_days_needed"]:
        return out
    b, half = slope(scale)
    kg_day, kg_se = b * KG, half * KG / 1.96
    eaten = list(food.values())
    se = math.sqrt(stdev(eaten) ** 2 / len(eaten) + (KCAL_PER_KG * kg_se) ** 2 + (KCAL_PER_KG_SD * kg_day) ** 2)
    out.update(ready=True, kcal=fmean(eaten) - KCAL_PER_KG * kg_day, se=se)
    return out


def watch(rows: list[dict], today: date) -> dict:
    """What the watch counted: each of the last days, and the usual. Today
    isn't over, so it's in neither average."""
    by = {r["day"]: r for r in rows if r["day"] <= today}
    full = [r for d, r in by.items() if 0 < (today - d).days <= WATCH_DAYS]
    week = [r["kcal"] for d, r in by.items() if 0 < (today - d).days <= 7]
    ready = len(full) >= WATCH_MIN
    return {"ready": ready, "usual": round(fmean(r["kcal"] for r in full)) if ready else None,
            "usual_active": round(fmean(r["active"] for r in full)) if ready else None,
            "week": round(fmean(week)) if len(week) >= 4 else None,
            "days": [{"date": d.isoformat(), "kcal": round(by[d]["kcal"]), "active": round(by[d]["active"])}
                     for d in sorted(by) if (today - d).days <= 7]}


def burn(goal: dict, lb: float, seen: dict, today: date, rest: Optional[float] = None,
         worn: Optional[dict] = None) -> dict:
    """Calories that hold the weight: the watch or an equation at first, then
    blended with what food and weight say, each weighted by how sure it is.
    rest: resting calories if given (e.g. measured), in place of the equation's."""
    guess = (rest or resting(lb, goal["height_in"], age_on(today, goal["birth_year"]), goal["sex"])) * ACTIVITY[goal["activity"]]
    sd, source = PRIOR_SD * guess, "an equation"
    if worn and worn["ready"]:
        guess = rest + worn["usual_active"] if rest else worn["usual"]
        sd, source = WATCH_SD * guess, "your watch"
    if seen["ready"]:
        w0, w1 = 1 / sd ** 2, 1 / seen["se"] ** 2
        guess, sd = (guess * w0 + seen["kcal"] * w1) / (w0 + w1), math.sqrt(1 / (w0 + w1))
    return {"kcal": guess, "low": guess - 1.96 * sd, "high": guess + 1.96 * sd,
            "source": "your food and weight" if seen["ready"] else source}


def protein(goal: dict, lb: Optional[float]) -> Optional[float]:
    if lb is None:
        return None
    # Above a BMI of 30 the extra weight needs little protein.
    kg = min(lb, lb_at_bmi(30, goal["height_in"])) * KG
    return float(round((1.6 if goal["trains"] else 0.8) * kg))


def _tens(v: float) -> int:
    return int(round(v / 10.0) * 10)


def _pounds(lb: float) -> str:
    return f"{lb:.1f}".removesuffix(".0") + " lb"


def check(goal: dict, lb: Optional[float], today: date, last: Optional[float] = None,
          say: Callable[[float], str] = _pounds) -> None:
    """Raises ValueError for a goal these rules don't cover or shouldn't help with.
    last: the latest weight however old. It's too old to set calories by, but
    not to refuse a goal to lose more. say: how to write a weight."""
    kind = goal["kind"]
    if kind not in KINDS or goal["rate"] not in RATES[kind]:
        raise ValueError(f"for {kind}, the rate must be one of {RATES.get(kind)}")
    if goal["sex"] not in FLOOR or goal["activity"] not in ACTIVITY:
        raise ValueError("unknown sex or activity")
    if not MIN_AGE <= age_on(today, goal["birth_year"]) <= 100:
        raise ValueError("These rules are for adults 19 and over. Check the birth year.")
    if not 48 <= goal["height_in"] <= 90:
        raise ValueError("Height should be from 48 to 90 inches (122 to 228 cm).")
    least = lb_at_bmi(UNDERWEIGHT, goal["height_in"])
    lowest = say(math.ceil(least))
    want = goal.get("target_lb")
    known = lb if lb is not None else last
    if kind == "lose" and known is not None and known <= least:
        raise ValueError(f"You're already at or under a healthy weight for your height ({lowest}), "
                         "so this app won't set a goal to lose more.")
    if want is not None:
        if want < least:
            raise ValueError(f"For your height, a goal weight should be at least {lowest}.")
        if want > 700:
            raise ValueError("That goal weight is too high to be right.")
        if lb is not None and ((kind == "gain" and want <= lb) or (kind == "lose" and want >= lb)):
            raise ValueError(f"To {kind}, the goal weight has to be {'above' if kind == 'gain' else 'below'} "
                             f"your weight now, {say(lb)}.")


def plan(goal: dict, days: list[tuple[date, float]], intake: dict[date, float], today: date,
         rest_typed: Optional[float] = None, worn: Optional[dict] = None) -> dict:
    """Today's targets and how it's going. days: from daily()."""
    lb = current(days, today)
    if lb is None:
        return {"status": "needs_weight"}
    kind, least = goal["kind"], lb_at_bmi(UNDERWEIGHT, goal["height_in"])
    want = goal.get("target_lb")
    status = "active"
    if want is not None and ((kind == "gain" and lb >= want) or (kind == "lose" and lb <= want)):
        status = "reached"
    elif kind == "lose" and lb <= least:
        status = "stopped"
    acting = kind if status == "active" else "maintain"
    per_week = lb * goal["rate"] / 100 * {"gain": 1, "lose": -1, "maintain": 0}[acting]
    seen = observed(days, intake, today)
    rest = resting(lb, goal["height_in"], age_on(today, goal["birth_year"]), goal["sex"])
    # Nobody burns less than at rest, day after day: food is missing from the
    # log. A target worked out from it would be too low to live on.
    log_short = seen["ready"] and seen["kcal"] < rest
    b = burn(goal, lb, {**seen, "ready": False} if log_short else seen, today, rest_typed, worn)
    target = b["kcal"] + per_week * KG * KCAL_PER_KG / 7
    floor = max(rest, FLOOR[goal["sex"]])
    floored = acting == "lose" and target < floor
    t = trend(days, today)
    value = bmi(lb, goal["height_in"])
    return {
        "status": status, "weight_lb": round(lb, 1), "bmi": round(value, 1), "underweight": value < UNDERWEIGHT,
        "healthy_from_lb": math.ceil(least),
        "calories": _tens(floor if floored else target), "calories_low": _tens(b["low"] + target - b["kcal"]),
        "calories_high": _tens(b["high"] + target - b["kcal"]), "at_floor": floored,
        "extra": _tens(floor if floored else target) - _tens(b["kcal"]),
        "burn": _tens(b["kcal"]), "burn_low": _tens(b["low"]), "burn_high": _tens(b["high"]), "burn_from": b["source"],
        "log_short": log_short,
        "protein_g": protein(goal, lb), "lb_per_week": round(per_week, 2),
        "weeks_left": math.ceil((want - lb) / per_week) if want is not None and per_week else None,
        "trend": t, "progress": progress(acting, per_week, t),
        "learning": {k: seen[k] for k in ("ready", "weighins", "weighins_needed", "food_days", "food_days_needed",
                                          "span", "span_needed")},
    }
