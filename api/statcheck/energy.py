"""Calories burned against your own average, and a weight goal worked out from
them. The goal's rules and their sources are in weight_goal.py."""

from datetime import date
from typing import Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel

import db
import weight_goal

from . import data
from .web import app


class BurnedDay(BaseModel):
    date: str
    kcal: int
    active: int
    vs_usual: Optional[int] = None  # kcal above (+) or below (-) usual; None for today, which isn't over


class CaloriesBurnedResponse(BaseModel):
    ready: bool  # enough full days for `usual`
    usual: Optional[int] = None
    usual_active: Optional[int] = None
    week: Optional[int] = None
    days: list[BurnedDay]
    note: str


def _watch() -> dict:
    """Active plus resting calories by local day, as weight_goal reads them."""
    span = weight_goal.WATCH_DAYS + 2
    active, resting = (dict(db.daily_mean("DailyStats", field, span, 0, data.LOCAL_TZ))
                       for field in ("activeKilocalories", "bmrKilocalories"))
    rows = [{"day": date.fromisoformat(day), "kcal": active[day] + rest, "active": active[day]}
            for day, rest in resting.items() if rest and day in active]
    return weight_goal.watch(rows, data.local_today())


@app.get("/health-calories-burned", response_model=CaloriesBurnedResponse)
def get_health_calories_burned():
    """Total calories burned (resting plus active, from the watch) on each of
    the last 7 days and today so far, against your own average over the last
    28 full days (`usual`; needs 14 of them) and 7 full days (`week`). Good for
    comparing your days with each other. As an absolute number a watch is
    often well off (Evenson et al. 2020; Fuller et al. 2020)."""
    worn = _watch()
    if not worn["days"]:
        raise HTTPException(status_code=404, detail="No calories from the watch in the last 7 days.")
    today = data.local_today().isoformat()
    return CaloriesBurnedResponse(
        **{**worn, "days": [BurnedDay(**d, vs_usual=d["kcal"] - worn["usual"] if worn["ready"] and d["date"] != today else None)
                            for d in worn["days"]]},
        note=(
            "Watch estimates: good for comparing your own days, less exact as a total. Today is still counting."
            if worn["ready"] else
            f"Fewer than {weight_goal.WATCH_MIN} full days in the last {weight_goal.WATCH_DAYS}, so there's no usual day yet."
        ),
    )


class WeighIn(BaseModel):
    date: date
    weight: float


class FoodDay(BaseModel):
    date: date
    kcal: float


class WeightGoalRequest(BaseModel):
    kind: Literal["gain", "maintain", "lose"]
    rate_pct_per_week: float = 0.0  # of body weight: gain 0.25 or 0.5, lose 0.25, 0.5 or 0.7, maintain 0
    sex: Literal["male", "female"]  # the resting-rate equation has only these two
    birth_year: int
    height: float  # cm, or inches
    units: Literal["metric", "imperial"] = "metric"  # kg and cm, or lb and inches, in the request and the answer
    target_weight: Optional[float] = None
    activity: Literal["low", "active", "very"] = "low"  # only used without enough watch data
    strength_training: bool = False
    resting_kcal: Optional[float] = None  # if measured; replaces the equation
    weigh_ins: Optional[list[WeighIn]] = None  # default: the ones Garmin Connect has
    food_days: list[FoodDay] = []  # only days with everything eaten logged


class WeightTrend(BaseModel):
    ready: bool
    weigh_ins: int
    weigh_ins_needed: int
    per_week: Optional[float] = None
    ci95_low: Optional[float] = None
    ci95_high: Optional[float] = None


class WeightGoalLearning(BaseModel):
    ready: bool
    weighins: int
    weighins_needed: int
    food_days: int
    food_days_needed: int
    span: int
    span_needed: int


class WeightGoalResponse(BaseModel):
    status: str  # active, reached, stopped (at the bottom of the healthy range) or needs_weight
    units: str
    weight: Optional[float] = None
    bmi: Optional[float] = None
    underweight: Optional[bool] = None
    healthy_from: Optional[float] = None  # the weight at a BMI of 18.5
    calories: Optional[int] = None
    calories_low: Optional[int] = None
    calories_high: Optional[int] = None
    at_floor: Optional[bool] = None
    burn: Optional[int] = None
    burn_low: Optional[int] = None
    burn_high: Optional[int] = None
    burn_from: Optional[str] = None  # an equation, your watch, or your food and weight
    log_short: Optional[bool] = None  # food logged is less than resting calories, so it wasn't used
    protein_g: Optional[float] = None
    weight_per_week: Optional[float] = None
    weeks_left: Optional[int] = None
    trend: Optional[WeightTrend] = None
    progress: Optional[str] = None
    learning: Optional[WeightGoalLearning] = None
    interpretation: str


def _garmin_weigh_ins() -> list[tuple[date, float]]:
    """garmin-grafana stores weigh-ins from Garmin Connect in grams."""
    points = db.daily_mean("BodyComposition", "weight", 400, 0, data.LOCAL_TZ)
    return [(date.fromisoformat(day), grams / 1000 / weight_goal.KG) for day, grams in points if grams]


def _goal_words(plan: dict) -> str:
    low, high = plan["burn_low"], plan["burn_high"]
    words = [f"About {plan['calories']} kcal a day. {plan['burn_from'][0].upper()}{plan['burn_from'][1:]} "
             f"put{'' if plan['burn_from'] == 'your food and weight' else 's'} what you burn at about {plan['burn']}, "
             f"but it could be anywhere from {low} to {high}."]
    if plan["status"] == "reached":
        words.append("The goal weight is reached, so these calories hold it.")
    if plan["status"] == "stopped":
        words.append("This is the bottom of the healthy range for this height, so these calories hold the weight instead.")
    if plan["at_floor"]:
        words.append("That is the least this will suggest, so the loss may be slower than the rate asked for.")
    if plan["log_short"]:
        words.append("The food logged adds up to less than a body burns at rest, so some is probably missing. It wasn't used.")
    if plan["underweight"]:
        words.append("This weight is under the healthy range for this height. If weight was lost without trying, see a clinician.")
    return " ".join(words)


@app.post("/health-weight-goal", response_model=WeightGoalResponse)
def post_health_weight_goal(req: WeightGoalRequest):
    """Daily calories and protein for gaining, maintaining or losing weight,
    each with how unsure it is. A POST only so that personal details stay out
    of the URL: nothing is stored.

    What you burn starts from the watch's last 28 days, or from the
    Mifflin-St Jeor equation and `activity` without them. Once weigh-ins and
    complete `food_days` cover the same 28+ days (12 weigh-ins, 14 food days),
    what your own weight did corrects it. 422s for anyone under 19, a rate
    outside the studied ones, or a goal to lose from or to an underweight BMI.
    For healthy adults: not for pregnancy, eating disorders or any condition
    that changes what you should eat."""
    metric = req.units == "metric"
    lb, inch = (weight_goal.KG, 2.54) if metric else (1.0, 1.0)  # one pound and one inch in the caller's units
    today = data.local_today()
    goal = {
        "kind": req.kind, "rate": req.rate_pct_per_week, "sex": req.sex, "birth_year": req.birth_year,
        "height_in": req.height / inch, "activity": req.activity, "trains": req.strength_training,
        "target_lb": None if req.target_weight is None else req.target_weight / lb,
    }
    given = _garmin_weigh_ins() if req.weigh_ins is None else [(w.date, w.weight / lb) for w in req.weigh_ins]
    if any(not 50 <= w <= 1000 for _, w in given):
        raise HTTPException(status_code=422, detail="A weigh-in is too low or too high to be right. Check `units`.")
    if req.resting_kcal is not None and not 700 <= req.resting_kcal <= 4000:
        raise HTTPException(status_code=422, detail="resting_kcal should be from 700 to 4000.")
    days = weight_goal.daily([(d, w) for d, w in given if d <= today])
    try:
        weight_goal.check(goal, weight_goal.current(days, today), today, days[-1][1] if days else None,
                          say=lambda w: f"{w * lb:.1f} {'kg' if metric else 'lb'}")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    plan = weight_goal.plan(goal, days, {f.date: f.kcal for f in req.food_days}, today, req.resting_kcal, _watch())
    if plan["status"] == "needs_weight":
        return WeightGoalResponse(status="needs_weight", units=req.units,
                                  interpretation=f"No weigh-in in the last {weight_goal.FRESH_DAYS} days to work from.")
    trend = plan["trend"]
    ends = {name: round(trend[key] * lb, 2) if trend["ready"] else None
            for name, key in (("per_week", "lb_per_week"), ("ci95_low", "low"), ("ci95_high", "high"))}
    same = ("status", "bmi", "underweight", "calories", "calories_low", "calories_high", "at_floor", "burn", "burn_low",
            "burn_high", "burn_from", "log_short", "protein_g", "weeks_left", "progress")
    return WeightGoalResponse(
        **{k: plan[k] for k in same}, units=req.units,
        weight=round(plan["weight_lb"] * lb, 1), healthy_from=round(plan["healthy_from_lb"] * lb, 1),
        weight_per_week=round(plan["lb_per_week"] * lb, 2),
        trend=WeightTrend(ready=trend["ready"], weigh_ins=trend["weighins"], weigh_ins_needed=weight_goal.TREND_MIN, **ends),
        learning=WeightGoalLearning(**plan["learning"]),
        interpretation=_goal_words(plan),
    )
