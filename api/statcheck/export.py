"""The data summary as markdown or PDF."""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from fastapi import HTTPException, Query, Response
from fastapi.responses import PlainTextResponse

from . import data
from .data import MEASUREMENT_BY_METRIC
from .patterns import get_health_outliers
from .trends import get_health_trend
from .web import app


# Broader metric set than SUMMARY_METRICS: the data summary is meant to be
# a comprehensive record you can bring to an appointment or share with a
# coach, so it uses the fuller set rather than the short snapshot list.
DATA_SUMMARY_METRICS = [
    ("restingHeartRate", "Resting Heart Rate", "bpm"),
    ("maxHeartRate", "Max Heart Rate", "bpm"),
    ("minHeartRate", "Min Heart Rate", "bpm"),
    ("sleepTimeSeconds", "Sleep Duration", "sec"),
    ("sleepScore", "Sleep Score", ""),
    ("avgOvernightHrv", "Overnight HRV", "ms"),
    ("restStressPercentage", "Calm Time (higher is better)", "%"),
    ("bodyBatteryAtWakeTime", "Body Battery at Wake", ""),
    ("bodyBatteryLowestValue", "Body Battery Daily Low", ""),
    ("VO2_max_value", "VO2 Max", "mL/kg/min"),
    ("totalSteps", "Steps", ""),
    ("averageRespirationValue", "Overnight Respiration", "brpm"),
    ("averageSpO2Value", "Overnight SpO2", "%"),
]

# The methodology appendix is a condensed pointer, not a full copy of
# docs/ANALYTICS.md, so a reader on paper still gets the key caveats about
# consumer-wearable data; docs/ANALYTICS.md holds the full detail.
DATA_SUMMARY_METHODOLOGY = """## Methodology & Data Quality Notes

- **Wrist-derived HRV, SpO2, stress, and sleep staging are consumer-grade
  estimates** (Garmin optical/PPG sensing), not medical-grade measurements.
  Useful for trends; not comparable to ECG-derived clinical values.
- **Trend classification** compares the period with the equal period before
  it. "Increasing" or "decreasing" needs a difference of at least half the
  earlier period's standard deviation and a 95% confidence interval that
  excludes no change; "stable" means a difference that size was ruled out;
  "inconclusive" means the days were too few or too variable to tell.
- **Outlier detection** uses a modified z-score (median + MAD, Iglewicz &
  Hoaglin 1993); a flagged point is unusual relative to this person's own
  recent data, not a population norm.
- This is a summary of consumer-wearable data, not a medical record or
  clinical assessment. Full methodology and citations are in the project's
  docs/ANALYTICS.md.
"""


def _daily_table_markdown(days: int, metrics: Optional[list] = None) -> str:
    """One row per calendar day, one column per DATA_SUMMARY_METRICS entry
    (or per entry of `metrics`)
    - the "raw daily tables" part of the export, distinct from the
    aggregated trend/outlier summary below it. Built from independent
    per-metric database queries (same as build_health_metric_response),
    then pivoted date-major so a reader can scan a single day's row
    across all metrics rather than one metric's column across all days."""
    metrics = metrics or DATA_SUMMARY_METRICS
    by_date: dict[str, dict[str, float]] = {}
    for metric, _, _ in metrics:
        measurement = MEASUREMENT_BY_METRIC[metric]
        for point in data.query_daily(metric, measurement, days):
            by_date.setdefault(point.date, {})[metric] = point.value

    if not by_date:
        return "*No data available in this window.*\n"

    header = "| Date | " + " | ".join(label for _, label, _ in metrics) + " |\n"
    header += "|---|" + "---|" * len(metrics) + "\n"
    rows = []
    for date in sorted(by_date.keys()):
        row_values = []
        for metric, _, unit in metrics:
            v = by_date[date].get(metric)
            row_values.append(f"{v:g}{unit}" if v is not None else "-")
        rows.append(f"| {date} | " + " | ".join(row_values) + " |")

    return header + "\n".join(rows) + "\n"


def _analytics_summary_markdown(days: int, metrics: Optional[list] = None) -> str:
    """The 'analytics summary' part of the export - trend classification
    and any outliers per metric over the same window as the raw table
    above, reusing the exact same in-process function calls /health-summary
    already uses for build_health_metric_response, plus direct calls to the
    get_health_trend/get_health_outliers route handlers (plain functions,
    no FastAPI request-scoped dependencies, so calling them directly here
    is safe - same pattern /health-summary already established for
    build_health_metric_response)."""
    lines = []
    for metric, label, unit in metrics or DATA_SUMMARY_METRICS:
        try:
            trend = get_health_trend(metric=metric, period_days=min(days, 90))
        except HTTPException:
            # Plain text, no markdown emphasis markers - metric field names
            # like VO2_max_value contain underscores
            # that collide with markdown's _italic_ syntax when wrapped in
            # them (e.g. "_...VO2_max_value..._" renders as "VO2maxvalue"
            # with the underscores silently eaten as emphasis markers,
            # confirmed by inspecting the actual rendered PDF output).
            lines.append(f"- **{label}:** not enough prior-period data yet to compute a trend.")
            continue

        unit_str = f" {unit}" if unit else ""
        line = (
            f"- **{label}:** {trend.current_mean:g}{unit_str} — {trend.direction} "
            f"({trend.percent_change:+.1f}% vs prior period)"
        )
        try:
            outliers = get_health_outliers(metric=metric, days=days)
            if outliers.outliers:
                dates = ", ".join(o.date for o in outliers.outliers)
                line += f" — {len(outliers.outliers)} outlier day(s): {dates}"
        except HTTPException:
            pass
        lines.append(line)

    return "\n".join(lines) + "\n"


def _resolve_data_summary_days(days: int, start: Optional[str]) -> int:
    """Shared by /health-data-summary and /health-data-summary-pdf so the
    `start` YYYY-MM-DD override logic (and its error message) exists in
    exactly one place."""
    if not start:
        return days
    try:
        start_date = datetime.strptime(start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail=f"start must be YYYY-MM-DD, got '{start}'")
    return max((datetime.now(ZoneInfo(data.LOCAL_TZ)).date() - start_date).days, 1)


DATA_SUMMARY_HEADING = (
    "# Health Data Summary\n\n"
    "_Consumer wearable data from Garmin, summarised against the wearer's own history. Not a medical record._\n\n"
)


def _build_data_summary_markdown(
    days: int,
    metrics: Optional[list] = None,
    methodology: Optional[str] = None,
    heading: Optional[str] = None,
) -> str:
    """Shared by /health-data-summary (returns this directly) and
    /health-data-summary-pdf (converts this to PDF via Gotenberg) - one
    code path building the document, not two. An extension can pass its
    own metric list, methodology notes and heading."""
    end_date = datetime.now(timezone.utc).astimezone(ZoneInfo(data.LOCAL_TZ)).strftime("%Y-%m-%d")
    start_date_label = (datetime.now(timezone.utc) - timedelta(days=days)).astimezone(ZoneInfo(data.LOCAL_TZ)).strftime("%Y-%m-%d")

    md = (heading or DATA_SUMMARY_HEADING) + f"**Period:** {start_date_label} to {end_date} ({days} days)\n\n"
    md += "## Raw Daily Values\n\n"
    md += _daily_table_markdown(days, metrics)
    md += "\n## Analytics Summary\n\n"
    md += _analytics_summary_markdown(days, metrics)
    md += "\n" + (methodology or DATA_SUMMARY_METHODOLOGY)
    return md


DATA_SUMMARY_DAYS_DESCRIPTION = "How many days back from today to include"
DATA_SUMMARY_START_DESCRIPTION = (
    "Optional YYYY-MM-DD. If given, overrides `days` by computing days-back-from-today "
    "from this date - the window always ends today, it cannot end in the past, since "
    "every analytics function in this codebase is 'days back from now', not an "
    "arbitrary historical range."
)


@app.get("/health-data-summary", response_class=PlainTextResponse)
def get_health_data_summary(
    days: int = Query(90, gt=0, le=730, description=DATA_SUMMARY_DAYS_DESCRIPTION),
    start: Optional[str] = Query(None, description=DATA_SUMMARY_START_DESCRIPTION),
):
    """Generates a single markdown data summary (for your own records, a
    coach, or to bring to an appointment):
    a raw daily table (one row per day, one column per tracked metric),
    an analytics summary (trend direction + outliers per metric, reusing
    the exact same computation every other endpoint uses), and a condensed
    methodology/data-quality appendix. Returns plain markdown text (not
    JSON) so it can be piped straight to a file or to /health-data-summary-pdf.
    days is capped at 730 (2 years) matching every other endpoint's window limit."""
    days = _resolve_data_summary_days(days, start)
    return _build_data_summary_markdown(days)


# Optional: a Gotenberg (https://gotenberg.dev) instance for PDF rendering.
# Leave unset to disable /health-data-summary-pdf (the markdown endpoint
# works without it).
GOTENBERG_URL = os.environ.get("GOTENBERG_URL", "")

# Minimal print-friendly wrapper - Gotenberg's Chromium markdown route
# requires a full HTML document containing this exact Go-template
# placeholder, not raw markdown alone. Table borders/padding matter because
# the daily table is a real multi-column pipe-table that needs to stay
# readable on a printed page.
DATA_SUMMARY_PDF_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8"><style>
  /* Landscape, not portrait - the raw daily table has ~20 columns (one
     per tracked metric), which doesn't fit a portrait page width at any
     readable font size. Confirmed by inspecting the actual rendered PDF:
     portrait clipped the rightmost 2-3 columns off the page entirely. */
  @page { margin: 1cm; size: A4 landscape; }
  body { font-family: sans-serif; font-size: 9pt; }
  table { border-collapse: collapse; width: 100%; font-size: 6.5pt; table-layout: fixed; }
  th, td { border: 1px solid #ccc; padding: 2px 3px; text-align: left; overflow-wrap: break-word; }
  th:first-child, td:first-child { white-space: nowrap; }
  h1 { font-size: 15pt; } h2 { font-size: 12pt; }
</style></head>
<body>{{ toHTML "export.md" }}</body></html>
"""


@app.get("/health-data-summary-pdf")
def get_health_data_summary_pdf(
    days: int = Query(90, gt=0, le=730, description=DATA_SUMMARY_DAYS_DESCRIPTION),
    start: Optional[str] = Query(None, description=DATA_SUMMARY_START_DESCRIPTION),
):
    """Same document as /health-data-summary, converted to a PDF via a
    Gotenberg service (set GOTENBERG_URL). Wraps the markdown in a minimal
    print-friendly HTML template and posts both files to Gotenberg's
    Chromium markdown route in one call. 503s if GOTENBERG_URL isn't set."""
    if not GOTENBERG_URL:
        raise HTTPException(status_code=503, detail="PDF export is disabled - set GOTENBERG_URL to enable it.")
    days = _resolve_data_summary_days(days, start)
    md = _build_data_summary_markdown(days)

    try:
        resp = requests.post(
            f"{GOTENBERG_URL}/forms/chromium/convert/markdown",
            files=[
                ("files", ("index.html", DATA_SUMMARY_PDF_TEMPLATE, "text/html")),
                ("files", ("export.md", md, "text/markdown")),
            ],
            timeout=30,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Gotenberg PDF conversion failed: {e}")

    end_date = datetime.now(timezone.utc).astimezone(ZoneInfo(data.LOCAL_TZ)).strftime("%Y-%m-%d")
    filename = f"health-data-summary-{end_date}.pdf"
    return Response(
        content=resp.content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
