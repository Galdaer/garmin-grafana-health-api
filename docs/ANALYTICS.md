# Analytics reference

Every analysis compares you with **your own history**, not with population
norms. Results are descriptive wellness information, not medical advice. See
the disclaimer in the README.

Full request and response schemas are in the live OpenAPI docs at
`http://<host>:8011/docs`.

## Conventions used throughout

- **Local-day bucketing.** Daily values are grouped by calendar day in
  `HEALTH_METRICS_TZ`. Grouping by UTC day (InfluxDB's `GROUP BY time(1d)`
  default) would assign overnight data to the wrong day. VO2 max and fitness
  age are the exception: garmin-grafana stores them at UTC midnight, so they
  stay on UTC days.
- **Smallest Worthwhile Change (SWC).** A change counts as real only when it
  exceeds 0.5 x the baseline's standard deviation (Hopkins 2000), so noisy
  metrics get a wider "stable" band than steady ones.
- **HRV on a log scale.** Overnight HRV is analysed as ln(HRV), as in most
  sport-science HRV work (Plews et al. 2013).
- **Robust outliers.** Outliers use the modified z-score (median and MAD,
  Iglewicz & Hoaglin 1993), with |z| > 3.5 as the cut-off.
- **Data quality flags.** Responses carry `is_stale`, `is_sparse`, `gap_days`
  and `data_quality_note` so thin or old data isn't reported with false
  confidence. `/health-trend` also sets `previous_is_sparse` when the window
  it compares against is too thin, such as a 90-day trend on 91 days of
  history.

## Endpoints

| Endpoint | What it answers |
|---|---|
| `GET /health-metric` | One metric over N days: latest, mean, min, max with dates, optional long-window mean |
| `GET /health-summary` | Snapshot of resting HR, sleep, HRV, stress and VO2 max in one call |
| `GET /health-trend` | Last N days vs the N days before, judged against SWC (VO2 max uses a 28-day window) |
| `GET /health-outliers` | Unusual individual days within a window |
| `GET /health-correlation` | Pearson correlation between two metrics, optionally testing day lags (e.g. stress today vs sleep in 3 days) |
| `GET /health-readiness` | Composite of resting HR, HRV and sleep score, each as a z-score against your previous 30 days, for the latest day that has all three (`is_stale` when that isn't today). HRV is the watch's overnight value at half weight, or a morning chest-strap reading at full weight when there's one today and 5+ earlier ones |
| `GET /health-baseline-deviation` | Whether resting HR has stayed 1.5+ SD above your own baseline for 2+ days in a row, with respiration, steps and sleep score as context. The baseline ends two weeks before the tested days so a slow shift can't hide in it |
| `GET /health-drift` | Slow, multi-signal change: the last 7 days vs the 60 before, across resting HR, HRV, sleep score, steps and respiration |
| `GET /health-weekend-pattern` | Weekday vs weekend difference for a metric |
| `GET /health-sleep-regularity` | Consistency of sleep onset and wake times (SD in minutes), from intraday sleep stages |
| `GET /health-circadian-rhythm` | Interdaily Stability, Intradaily Variability and Relative Amplitude from 15-minute step data (Van Someren et al. 1999) |
| `GET /health-body-battery-cycle` | Overnight Body Battery charge rate vs daytime drain rate |
| `GET /health-threshold-count` | On how many days a metric met your own threshold (e.g. "resting HR at most 55") |
| `GET /health-active-rest-comparison` | An outcome (e.g. sleep score) on more-active vs less-active days, with an optional next-day lag |
| `GET /health-lifestyle-effects` | For each Garmin Connect lifestyle-journal behaviour (alcohol, caffeine, fasting, ...), next-night sleep score, HRV and resting HR after "yes" days vs "no" days. Unlogged days count in neither group; thin groups are reported as not analyzable or low-confidence |
| `GET /health-heart-rate-recovery` | Heart rate drop 60 seconds after peak effort in a recorded activity, or over the shorter window captured if the recording ends sooner |
| `GET /health-was-active-recently` | Whether a recorded activity overlaps the last N minutes (useful for home-automation rules) |
| `GET /health-data-summary` | Markdown document: daily table, trend and outlier summary, methodology notes |
| `GET /health-data-summary-pdf` | The same as a PDF (needs `GOTENBERG_URL`) |
| `GET /health-period-comparison` | Sleep score, HRV, resting HR and steps during a period (a note's `date` to `end_date`, or still under way) vs the 28 days before it, each judged against the baseline's Smallest Worthwhile Change. Notes overlapping the window are returned with it |
| `POST /annotation`, `GET /annotations` | Log and list context notes ("travel week") in a `HealthAnnotations` measurement. Optional `end_date` (last day, inclusive) makes a note cover a period |
| `POST /heart-vitals` | Log a home blood-pressure reading (sitting or standing). If a reading of the other posture was logged within 15 minutes, also returns the orthostatic check: a drop of 20+ mmHg systolic or 10+ mmHg diastolic on standing (Freeman et al. 2011), and separately whether pulse rose 30+ bpm |
| `GET /heart-vitals-history` | Logged readings with their AHA/ACC category, and the category of the mean per posture (home-monitoring guidance judges the mean of several readings, not one) |
| `DELETE /heart-vitals/last`, `DELETE /heart-vitals/last-pair` | Remove a mistaken reading, or the last sitting + standing pair (only readings within 15 minutes of each other count as a pair; otherwise just the newest is removed) |
| `GET /health-morning-hrv` | lnRMSSD from short seated chest-strap recordings each morning, with the 7-day mean and CV once there are 3+ readings that week (Plews et al. 2014). Needs the R-R extractor |
| `GET /health-sample-entropy` | Sample Entropy (Richman & Moorman 2000) of an activity's artifact-corrected R-R intervals. Needs the R-R extractor |
| `GET /health-dfa-alpha1` | DFA alpha1 over the whole activity and in rolling 2-minute windows, with the first sustained crossing of 0.75 as a personal aerobic-threshold estimate. Needs the R-R extractor |
| `GET /health-metrics/available` | Every metric name and its source measurement |

## Known limits

- **Wrist sensors.** Wrist HRV, SpO2, stress and sleep staging are
  consumer-grade estimates. They're useful for trends against your own
  baseline, not as absolute values.
- **Heart rate recovery.** Many recordings stop soon after peak effort, so
  the captured recovery window is often shorter than the standard 60 seconds.
  The response states how many seconds were actually captured. Standing still
  for 60-90 seconds before stopping a recording gives a full window.
- **Body Battery** has only moderate independent validation, so its rates are
  treated as directional.
- **Chest-strap analysis** needs R-R intervals, which only an ECG chest strap
  (such as the Garmin HRM-200) records, and the optional R-R extractor to
  fetch them. DFA alpha1 thresholds come from studies of trained athletes;
  treat the crossing heart rate as a personal estimate, not a lab result.
- **Blood pressure** categories use the AHA/ACC thresholds. A single home
  reading is informational; use the mean over several days, from a
  validated cuff.
- **Database support.** InfluxDB 1.x (garmin-grafana's default) and
  garmin-grafana's PostgreSQL backend, with identical results. InfluxDB 3 is
  not supported: its open-source edition only answers queries over the last
  72 hours, and every analysis here needs weeks of history.
