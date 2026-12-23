"""Groups of days compared: threshold counts, active and rest days, lifestyle
journal entries, and two date ranges."""

import statistics
from datetime import datetime, timedelta
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import BaseModel

import db
import stats

from . import data
from .data import MEASUREMENT_BY_METRIC, MetricName, PARTIAL_TODAY_METRICS, RUNNING_TOTAL_METRICS, complete_days, local_date, local_today
from .trends import compare_metric_days
from .web import app


# Threshold-crossing count, inspired by Google's PHIA
# paper (Nature Communications, "Transforming wearable data into personal
# health insights using large language model agents") - their objective-
# query benchmark's canonical example was literally "On how many of the
# last seven days did I exceed 5000 steps?", a query SHAPE none of this
# file's existing endpoints answer: every other endpoint asks "what's the
# trend/outlier/correlation," not "how consistently am I clearing a bar I
# care about" (a step goal, a sleep-duration target, a resting-HR ceiling).
class ThresholdCountResponse(BaseModel):
    metric: str
    days: int
    threshold: float
    direction: Literal["at_least", "at_most"]
    point_count: int
    days_meeting_threshold: int
    percent_meeting_threshold: float
    dates_meeting_threshold: list[str]


@app.get("/health-threshold-count", response_model=ThresholdCountResponse)
def get_health_threshold_count(
    metric: MetricName = Query(..., description="Metric field name to query"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
    threshold: float = Query(..., description="The value to compare each day's reading against"),
    direction: Literal["at_least", "at_most"] = Query(
        "at_least", description="'at_least' counts days >= threshold, 'at_most' counts days <= threshold"
    ),
):
    """Window: last `days` (default 30). Baseline: none (caller's threshold).
    n: `point_count` (days with data), of which `days_meeting_threshold`.

    Counts how many days in the window meet a caller-specified threshold
    - e.g. "how many of the last 30 days was resting HR at most 55" or "how
    many nights did I get at least 7 hours of sleep." Unlike every other
    endpoint here, the threshold is NOT derived from the data itself (no
    baseline/SWC/z-score) - it's a plain literal the caller supplies,
    matching how a person actually thinks about a personal goal or limit
    ("under 55bpm," "at least 7 hours"), not a statistical concept."""
    measurement = MEASUREMENT_BY_METRIC[metric]
    points = data.query_daily(metric, measurement, days)

    if not points:
        raise HTTPException(status_code=404, detail=f"No data found for {metric} in the last {days} days.")

    passed_for_good = metric in RUNNING_TOTAL_METRICS and points[-1].value > threshold
    if metric in PARTIAL_TODAY_METRICS and points[-1].date == local_today().isoformat() and not passed_for_good:
        # Today can still change sides, so it's undecided. A running total
        # that is past the threshold stays past it, so it counts already.
        points = points[:-1]
        if not points:
            raise HTTPException(status_code=404, detail=f"No complete days found for {metric} in the last {days} days.")

    if direction == "at_least":
        matching = [p for p in points if p.value >= threshold]
    else:
        matching = [p for p in points if p.value <= threshold]

    return ThresholdCountResponse(
        metric=metric,
        days=days,
        threshold=threshold,
        direction=direction,
        point_count=len(points),
        days_meeting_threshold=len(matching),
        percent_meeting_threshold=round(len(matching) / len(points) * 100, 1),
        dates_meeting_threshold=[p.date for p in matching],
    )


# Active-vs-rest-day comparison - the second gap surfaced
# by the PHIA paper: their open-ended query benchmark includes "Do I get
# better sleep after exercising?", a query shape none of this file's
# existing endpoints answer. /health-correlation compares two CONTINUOUS
# series to each other; this compares an OUTCOME metric's mean between two
# GROUPS of days (active vs. rest), which is the same statistical shape as
# /health-weekend-pattern (weekday vs. weekend) - reuses that pattern
# (median-split instead of calendar-day-split, SWC-based significance
# instead of a flat percent band) rather than inventing new machinery.
#
# "Active day" is defined RELATIVE TO THIS PERSON'S OWN data (above-median
# activeKilocalories) rather than a fixed calorie threshold - matches the
# personal-baseline philosophy already used by the readiness index and
# baseline-deviation endpoints, since a fixed number wouldn't fit every
# fitness level.
ACTIVE_REST_MIN_DAYS_PER_GROUP = 4  # same reasoning as WEEKEND_PATTERN_MIN_OCCURRENCES


class ActiveRestComparisonResponse(BaseModel):
    outcome_metric: str
    days: int
    lag_days: int
    active_day_threshold_kcal: float
    active_day_count: int
    rest_day_count: int
    active_day_mean: float
    rest_day_mean: float
    percent_difference: float
    direction: Literal["higher_after_active_days", "higher_after_rest_days", "no_meaningful_difference", "inconclusive"]
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None


@app.get("/health-active-rest-comparison", response_model=ActiveRestComparisonResponse)
def get_health_active_rest_comparison(
    outcome_metric: MetricName = Query(..., description="Metric to compare between active and rest days"),
    days: int = Query(30, gt=0, le=730, description="How many days back to query"),
    lag_days: int = Query(
        0, ge=0, le=3, description="0 = same calendar day, 1 = the day AFTER activity (e.g. sleep quality the night after exercising)"
    ),
):
    """Window: last `days` (default 30). Baseline: the rest-day mean. n:
    `active_day_count` / `rest_day_count`.

    Compares outcome_metric's mean on above-median-activity days
    ("active") vs at-or-below-median days ("rest"), e.g. "do I sleep
    better after exercising" -> outcome_metric=sleepScore, lag_days=1.
    "Active" is defined by a median split of activeKilocalories over the
    SAME window (not a fixed calorie number), since a fixed threshold
    wouldn't fit every fitness level. Today is left out of the split: its
    calorie count isn't final. Same test as /health-trend, with "inconclusive"
    when the days can't settle it; difference_ci95_low..high is the likely
    range of active minus rest. Requires at least
    ACTIVE_REST_MIN_DAYS_PER_GROUP distinct days in EACH group after
    applying the lag, or 422s."""
    activity_points = complete_days(
        "activeKilocalories", data.query_daily("activeKilocalories", MEASUREMENT_BY_METRIC["activeKilocalories"], days)
    )
    if not activity_points:
        raise HTTPException(status_code=404, detail=f"No activeKilocalories data found in the last {days} days.")

    activity_values = sorted(p.value for p in activity_points)
    median_kcal = statistics.median(activity_values)

    active_dates = {p.date for p in activity_points if p.value > median_kcal}
    rest_dates = {p.date for p in activity_points if p.value <= median_kcal}

    if lag_days > 0:
        active_dates = {(datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat() for d in active_dates}
        rest_dates = {(datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat() for d in rest_dates}

    outcome_measurement = MEASUREMENT_BY_METRIC[outcome_metric]
    # Query a slightly wider window than the activity data to make sure the
    # lag-shifted outcome dates (which can land after the activity window's
    # own end) are actually covered.
    outcome_points = complete_days(outcome_metric, data.query_daily(outcome_metric, outcome_measurement, days + lag_days))
    if not outcome_points:
        raise HTTPException(status_code=404, detail=f"No data found for {outcome_metric} in the last {days} days.")

    outcome_by_date = {p.date: p.value for p in outcome_points}
    active_values = {d: outcome_by_date[d] for d in active_dates if d in outcome_by_date}
    rest_values = {d: outcome_by_date[d] for d in rest_dates if d in outcome_by_date}

    if len(active_values) < ACTIVE_REST_MIN_DAYS_PER_GROUP or len(rest_values) < ACTIVE_REST_MIN_DAYS_PER_GROUP:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only {len(active_values)} active-day and {len(rest_values)} rest-day point(s) with "
                f"matching {outcome_metric} data - need at least {ACTIVE_REST_MIN_DAYS_PER_GROUP} of each "
                "to compare reliably."
            ),
        )

    other_days = {d: v for d, v in outcome_by_date.items() if d not in active_values and d not in rest_values}
    comparison = compare_metric_days(outcome_metric, active_values, rest_values, other_days)
    direction: Literal[
        "higher_after_active_days", "higher_after_rest_days", "no_meaningful_difference", "inconclusive"
    ] = {
        "higher": "higher_after_active_days", "lower": "higher_after_rest_days", "same": "no_meaningful_difference"
    }.get(comparison.result.verdict(), "inconclusive")  # type: ignore[assignment]

    return ActiveRestComparisonResponse(
        outcome_metric=outcome_metric,
        days=days,
        lag_days=lag_days,
        active_day_threshold_kcal=round(median_kcal, 1),
        active_day_count=len(active_values),
        rest_day_count=len(rest_values),
        active_day_mean=round(statistics.fmean(active_values.values()), 2),
        rest_day_mean=round(statistics.fmean(rest_values.values()), 2),
        percent_difference=comparison.percent_difference,
        direction=direction,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
    )


# Lifestyle-journal effects: garmin-grafana stores the Garmin Connect
# lifestyle journal (alcohol, caffeine, fasting, custom behaviours) in
# LifestyleJournal, one point per behaviour per logged day, tagged with the
# behaviour's name, at UTC midnight of the logged date (hence its place in
# UTC_MIDNIGHT_MEASUREMENTS). status is 1 for "yes" and 0 otherwise; value
# is the summed amount (drinks, cups) when the behaviour has one. A day with
# no point was not logged at all, which is not the same as "no", so it is
# left out of both groups.
#
# Same statistical shape as /health-active-rest-comparison (two groups of
# days, outcome shifted by lag_days, judged against the "no" group), but run once per behaviour and per outcome, and a
# behaviour without enough days in either group is reported as such instead
# of failing the whole request.
LIFESTYLE_MIN_DAYS_PER_GROUP = ACTIVE_REST_MIN_DAYS_PER_GROUP
# Below this many days in either group a result is returned but marked
# low_confidence: four evenings is enough to compute a mean, not to trust it.
LIFESTYLE_CONFIDENT_DAYS_PER_GROUP = 10
LIFESTYLE_DEFAULT_OUTCOMES = ["sleepScore", "avgOvernightHrv", "restingHeartRate"]


class LifestyleOutcome(BaseModel):
    metric: str
    yes_day_count: int
    no_day_count: int
    yes_mean: Optional[float] = None
    no_mean: Optional[float] = None
    percent_difference: Optional[float] = None
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None
    direction: Literal[
        "higher_after_yes", "lower_after_yes", "no_meaningful_difference", "inconclusive", "not_enough_days"
    ] = "inconclusive"
    low_confidence: bool = False


class LifestyleBehaviorEffect(BaseModel):
    behavior: str
    yes_days: int
    no_days: int
    mean_amount_on_yes_days: Optional[float] = None
    analyzable: bool
    note: Optional[str] = None
    outcomes: list[LifestyleOutcome]


class LifestyleEffectsResponse(BaseModel):
    days: int
    lag_days: int
    min_days_per_group: int
    behaviors: list[LifestyleBehaviorEffect]


def _compare_groups(
    metric: str, yes: dict[str, float], no: dict[str, float], other_days: dict[str, float]
) -> tuple[LifestyleOutcome, Optional[stats.Comparison]]:
    """The outcome without its direction, which depends on every other
    comparison in the same request (see get_health_lifestyle_effects)."""
    if len(yes) < LIFESTYLE_MIN_DAYS_PER_GROUP or len(no) < LIFESTYLE_MIN_DAYS_PER_GROUP:
        return LifestyleOutcome(
            metric=metric, yes_day_count=len(yes), no_day_count=len(no), direction="not_enough_days"
        ), None
    comparison = compare_metric_days(metric, yes, no, other_days)
    return LifestyleOutcome(
        metric=metric,
        yes_day_count=len(yes),
        no_day_count=len(no),
        yes_mean=round(statistics.fmean(yes.values()), 2),
        no_mean=round(statistics.fmean(no.values()), 2),
        percent_difference=comparison.percent_difference,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
        direction="inconclusive",
        low_confidence=min(len(yes), len(no)) < LIFESTYLE_CONFIDENT_DAYS_PER_GROUP,
    ), comparison.result


def verdicts_together(results: list[stats.Comparison]) -> list[stats.Verdict]:
    """Verdicts for comparisons made in one request, corrected for their
    number: test 30 things and one or two would look real by luck."""
    adjusted = stats.adjust_p_values([result.p_value for result in results])
    return [result.verdict(p_value) for result, p_value in zip(results, adjusted)]


@app.get("/health-lifestyle-effects", response_model=LifestyleEffectsResponse)
def get_health_lifestyle_effects(
    days: int = Query(90, gt=0, le=730, description="How many days back to query"),
    lag_days: int = Query(
        1, ge=0, le=3, description="1 = the night/day AFTER the logged day (e.g. sleep after an evening drink), 0 = same day"
    ),
    outcome_metric: Optional[MetricName] = Query(
        None, description="One outcome to compare; default: sleepScore, avgOvernightHrv and restingHeartRate"
    ),
):
    """Window: last `days` (default 90). Baseline: the outcome's mean after
    days logged "no". n: `yes_day_count` / `no_day_count` per outcome.

    For each behaviour in the Garmin Connect lifestyle journal (alcohol,
    morning caffeine, fasting, ...), compares an outcome after days logged
    "yes" against days logged "no", e.g. "does alcohol lower my HRV the
    next night?". Unlogged days count in neither group. A difference counts
    as real only when it reaches the Smallest Worthwhile Change of the "no"
    days and stays significant after correcting for how many behaviours and
    outcomes were compared; otherwise it's "inconclusive", or
    "no_meaningful_difference" when a difference that big is ruled out.
    difference_ci95_low..high (yes minus no) isn't corrected, so it can
    exclude zero on an inconclusive result. Behaviours with fewer than LIFESTYLE_MIN_DAYS_PER_GROUP days in a
    group are listed with analyzable=false and a note, not a number. This is
    a correlation in your own data, not proof of cause."""
    since = timedelta(days=days)
    behaviors = sorted(db.distinct_tag_values(["LifestyleJournal"], "behavior", since=since))
    if not behaviors:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No lifestyle journal entries in the last {days} days. Log behaviours in Garmin Connect "
                "and keep 'lifestyle' in garmin-grafana's FETCH_SELECTION (it is there by default)."
            ),
        )

    outcome_metrics = [outcome_metric] if outcome_metric else LIFESTYLE_DEFAULT_OUTCOMES
    outcome_by_metric = {
        m: {p.date: p.value for p in complete_days(m, data.query_daily(m, MEASUREMENT_BY_METRIC[m], days + lag_days))}
        for m in outcome_metrics
    }

    def shift(day: str) -> str:
        return (datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=lag_days)).isoformat()

    results = []
    compared: list[tuple[LifestyleOutcome, stats.Comparison]] = []
    for behavior in behaviors:
        tags = {"behavior": behavior}
        status_by_day = dict(db.daily_mean("LifestyleJournal", "status", days, 0, "UTC", tags))
        if not status_by_day:
            # InfluxDB's tag listing can ignore the time filter, so a
            # behaviour last logged before the window still shows up here.
            continue
        yes = [d for d, v in status_by_day.items() if v >= 0.5]
        no = [d for d, v in status_by_day.items() if v < 0.5]
        amounts = dict(db.daily_mean("LifestyleJournal", "value", days, 0, "UTC", tags))
        yes_amounts = [amounts[d] for d in yes if amounts.get(d)]
        mean_amount = round(sum(yes_amounts) / len(yes_amounts), 2) if yes_amounts else None

        outcomes = []
        for m in outcome_metrics:
            by_date = outcome_by_metric[m]
            yes_values = {shift(d): by_date[shift(d)] for d in yes if shift(d) in by_date}
            no_values = {shift(d): by_date[shift(d)] for d in no if shift(d) in by_date}
            other_days = {d: v for d, v in by_date.items() if d not in yes_values and d not in no_values}
            outcome, comparison = _compare_groups(m, yes_values, no_values, other_days)
            outcomes.append(outcome)
            if comparison is not None:
                compared.append((outcome, comparison))

        analyzable = any(o.direction != "not_enough_days" for o in outcomes)
        note = None
        if not yes:
            note = f"Never logged 'yes' in the last {days} days, so there is nothing to compare."
        elif not no:
            note = f"Never logged 'no' in the last {days} days, so there is nothing to compare against."
        elif any(o.low_confidence for o in outcomes if o.direction != "not_enough_days"):
            note = (
                f"Based on only {len(yes)} 'yes' and {len(no)} 'no' day(s): treat as a hint until each group "
                f"has at least {LIFESTYLE_CONFIDENT_DAYS_PER_GROUP} days."
            )
        elif not analyzable:
            note = (
                f"Only {len(yes)} 'yes' and {len(no)} 'no' day(s) logged; each group needs at least "
                f"{LIFESTYLE_MIN_DAYS_PER_GROUP} days with outcome data. Keep logging to get a result."
            )
        results.append(
            LifestyleBehaviorEffect(
                behavior=behavior,
                yes_days=len(yes),
                no_days=len(no),
                mean_amount_on_yes_days=mean_amount,
                analyzable=analyzable,
                note=note,
                outcomes=outcomes,
            )
        )

    if not results:
        raise HTTPException(status_code=404, detail=f"No lifestyle journal entries in the last {days} days.")

    for (outcome, _), verdict in zip(compared, verdicts_together([c for _, c in compared])):
        outcome.direction = {
            "higher": "higher_after_yes", "lower": "lower_after_yes", "same": "no_meaningful_difference"
        }.get(verdict, "inconclusive")  # type: ignore[assignment]

    return LifestyleEffectsResponse(
        days=days, lag_days=lag_days, min_days_per_group=LIFESTYLE_MIN_DAYS_PER_GROUP, behaviors=results
    )


# Period comparison: "did the holiday / the new medication / the training
# block change anything?" Compares each metric during a period (usually one
# from a note with an end_date) against the days just before it, with the same
# test as /health-trend.
PERIOD_DEFAULT_METRICS = ["sleepScore", "avgOvernightHrv", "restingHeartRate", "totalSteps"]
PERIOD_MIN_DAYS = 4  # per side, to compute a mean and an SD at all
PERIOD_CONFIDENT_DAYS = 10  # below this on either side, low_confidence


class PeriodMetricComparison(BaseModel):
    metric: str
    period_day_count: int
    baseline_day_count: int
    period_mean: Optional[float] = None
    baseline_mean: Optional[float] = None
    percent_difference: Optional[float] = None
    smallest_worthwhile_change: Optional[float] = None
    # 95% confidence interval of the difference, in the metric's units.
    difference_ci95_low: Optional[float] = None
    difference_ci95_high: Optional[float] = None
    direction: Literal[
        "higher_during_period", "lower_during_period", "no_meaningful_difference", "inconclusive", "not_enough_days"
    ] = "inconclusive"
    low_confidence: bool = False


class PeriodComparisonResponse(BaseModel):
    start_date: str
    end_date: str
    is_ongoing: bool
    days_elapsed: int
    baseline_start: str
    baseline_end: str
    min_days: int
    metrics: list[PeriodMetricComparison]
    annotations: list[dict]
    note: Optional[str] = None


def _compare_period(
    metric: str, period: dict[str, float], baseline: dict[str, float]
) -> tuple[PeriodMetricComparison, Optional[stats.Comparison]]:
    """As _compare_groups: the direction is filled in once all are known."""
    counts = {"metric": metric, "period_day_count": len(period), "baseline_day_count": len(baseline)}
    if len(period) < PERIOD_MIN_DAYS or len(baseline) < PERIOD_MIN_DAYS:
        return PeriodMetricComparison(**counts, direction="not_enough_days"), None
    comparison = compare_metric_days(metric, period, baseline)
    return PeriodMetricComparison(
        **counts,
        period_mean=round(statistics.fmean(period.values()), 2),
        baseline_mean=round(statistics.fmean(baseline.values()), 2),
        percent_difference=comparison.percent_difference,
        smallest_worthwhile_change=comparison.smallest_worthwhile_change,
        difference_ci95_low=comparison.ci95_low,
        difference_ci95_high=comparison.ci95_high,
        direction="inconclusive",
        low_confidence=min(len(period), len(baseline)) < PERIOD_CONFIDENT_DAYS,
    ), comparison.result


@app.get("/health-period-comparison", response_model=PeriodComparisonResponse)
def get_health_period_comparison(
    start_date: str = Query(..., description="First day of the period, YYYY-MM-DD (a note's date)"),
    end_date: Optional[str] = Query(
        None, description="Last day of the period, inclusive (a note's end_date); default and cap: today"
    ),
    baseline_days: int = Query(28, ge=7, le=180, description="Days just before start_date to compare against"),
    metric: Optional[MetricName] = Query(
        None, description="One metric; default: sleepScore, avgOvernightHrv, restingHeartRate, totalSteps"
    ),
):
    """Window: start_date..end_date (default today). Baseline: the
    `baseline_days` (default 28) days just before start_date. n:
    `period_day_count` / `baseline_day_count` per metric.

    Did something change during a period, such as a holiday, a new
    medication or a training block? Take the dates from /annotations (a
    note's date and end_date). A difference counts as real only when it
    reaches the Smallest Worthwhile Change of the baseline days and stays
    significant after correcting for the number of metrics; "inconclusive"
    means the days can't settle it. difference_ci95_low..high (period minus
    baseline) isn't corrected. A period
    still under way (end_date today or later) is compared on the days so
    far and marked is_ongoing; today's step count is left out because the
    day isn't over. Each side needs PERIOD_MIN_DAYS days; results are
    low_confidence below PERIOD_CONFIDENT_DAYS. A difference in your own
    data, not proof of what caused it."""
    today = datetime.now(ZoneInfo(data.LOCAL_TZ)).date()
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else today
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid start_date or end_date - expected YYYY-MM-DD.")
    if end < start:
        raise HTTPException(status_code=422, detail="end_date is before start_date.")
    if start > today:
        raise HTTPException(status_code=422, detail="start_date is in the future; there is nothing to compare yet.")
    is_ongoing = end >= today
    end = min(end, today)
    baseline_start = start - timedelta(days=baseline_days)
    baseline_end = start - timedelta(days=1)
    span_days = (today - baseline_start).days + 1
    if span_days > 730:
        raise HTTPException(status_code=422, detail="The baseline starts more than 730 days ago.")

    results = []
    compared: list[tuple[PeriodMetricComparison, stats.Comparison]] = []
    for m in [metric] if metric else PERIOD_DEFAULT_METRICS:
        last_day = end - timedelta(days=1) if (m in PARTIAL_TODAY_METRICS and end == today) else end
        by_date = {p.date: p.value for p in data.query_daily(m, MEASUREMENT_BY_METRIC[m], span_days)}
        period = {d: v for d, v in by_date.items() if start.isoformat() <= d <= last_day.isoformat()}
        baseline = {d: v for d, v in by_date.items() if baseline_start.isoformat() <= d <= baseline_end.isoformat()}
        result, comparison = _compare_period(m, period, baseline)
        results.append(result)
        if comparison is not None:
            compared.append((result, comparison))
    for (result, _), verdict in zip(compared, verdicts_together([c for _, c in compared])):
        result.direction = {
            "higher": "higher_during_period", "lower": "lower_during_period", "same": "no_meaningful_difference"
        }.get(verdict, "inconclusive")  # type: ignore[assignment]

    notes = [
        {"date": day, "text": text, "end_date": note_end}
        for day, text, note_end in (
            (local_date(t), text, note_end) for t, text, note_end in db.list_annotations(timedelta(days=span_days))
        )
        if day <= end.isoformat() and (note_end or day) >= baseline_start.isoformat()
    ]
    note = None
    if all(r.direction == "not_enough_days" for r in results):
        note = (
            f"Each side needs at least {PERIOD_MIN_DAYS} days with data. "
            + ("The period is still under way; check again in a few days." if is_ongoing else "")
        ).strip()
    elif any(r.low_confidence for r in results if r.direction != "not_enough_days"):
        note = (
            f"Fewer than {PERIOD_CONFIDENT_DAYS} days on one side for some metrics: treat those as a hint, "
            "not a finding."
        )

    return PeriodComparisonResponse(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        is_ongoing=is_ongoing,
        days_elapsed=(end - start).days + 1,
        baseline_start=baseline_start.isoformat(),
        baseline_end=baseline_end.isoformat(),
        min_days=PERIOD_MIN_DAYS,
        metrics=results,
        annotations=notes,
        note=note,
    )
