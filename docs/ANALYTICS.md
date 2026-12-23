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
- **Change, no change, or can't tell.** Comparisons of two sets of days answer
  one of three things. See [How changes are judged](#how-changes-are-judged).
- **Unfinished days.** Steps, distance and active calories grow until
  midnight, so today is left out wherever days are compared or averaged. The
  same goes for the share of the day spent at rest (`restStressPercentage`:
  higher is calmer, and near 100% just after midnight) and the day's lowest
  Body Battery.
- **HRV on a log scale.** Overnight HRV is analysed as ln(HRV), as in most
  sport-science HRV work (Plews et al. 2013).
- **Robust outliers.** Outliers use the modified z-score (median and MAD,
  Iglewicz & Hoaglin 1993), with |z| > 3.5 as the cut-off.
- **Data quality flags.** Responses carry `is_stale`, `is_sparse`, `gap_days`
  and `data_quality_note` so thin or old data isn't reported with false
  confidence. `/health-trend` also sets `previous_is_sparse` when the window
  it compares against is too thin, such as a 90-day trend on 91 days of
  history.

## How changes are judged

`/health-trend`, `/health-drift`, `/health-weekend-pattern`,
`/health-active-rest-comparison`, `/health-lifestyle-effects` and
`/health-period-comparison` share one test (`api/stats.py`):

| Answer | When |
|---|---|
| Changed (`increasing`, `worse`, `higher_after_yes`, ...) | The means differ by at least 0.5 x the baseline's standard deviation (the Smallest Worthwhile Change, SWC), **and** the 95% confidence interval of the difference excludes zero |
| No meaningful change (`stable`, `no_meaningful_difference`) | The 90% confidence interval lies entirely within +/- SWC, so a change that big is ruled out |
| `inconclusive` | Neither: the days are too few or too variable to tell |

Trends compare 28 days by default. `inconclusive` is the usual answer for a
7-day trend, because a week rarely holds enough evidence. Allow around 90 days
to confirm that nothing changed. Each response includes the interval, for
example `change_ci95_low` and `change_ci95_high`.

**Why these rules:**

- **0.5 SD as the size that matters.** Across 38 studies the smallest
  difference patients noticed averaged about half a standard deviation
  ([Norman et al. 2003](https://doi.org/10.1097/01.MLR.0000062554.74615.4C)).
  Those were quality-of-life scores, not wearable data, and later work finds
  values from 0.3 to 0.5 SD, so treat it as a convention. Sport science uses
  the same idea as the SWC (Hopkins 2000).
- **Size alone isn't enough.** Averages of a few noisy days often differ by
  0.5 SD by luck. Judging the confidence interval against the smallest change
  that matters, with separate answers for "no change" and "can't tell", is
  equivalence testing
  ([Lakens et al. 2018](https://doi.org/10.1177/2515245918770963)).
  Magnitude-based inference, long paired with the SWC in sport science, is
  not used: it raises the false-positive rate
  ([Sainani 2018](https://doi.org/10.1249/MSS.0000000000001645)).
- **Consecutive days are alike.** A week of similar days holds less
  information than seven independent readings, so intervals are widened by the
  day-to-day autocorrelation in your own data, as in t-tests for
  single-person trials
  ([Tang & Landes 2020](https://doi.org/10.1371/journal.pone.0228077)).
- **Many tests at once.** Lifestyle effects and period comparisons correct for
  the number of comparisons in the request (Benjamini & Hochberg 1995).
  Drift doesn't, but only calls it multi-signal when two or more signals agree.
- **Correlations** get the same treatment: the interval uses an effective
  sample size, since two slowly drifting series look related by accident
  ([Afyouni et al. 2019](https://doi.org/10.1016/j.neuroimage.2019.05.011)),
  and the best lag must survive a Bonferroni correction for every lag tried
  (`best_lag_is_conclusive`).

**How well it works.** On simulated days with no real change, the earlier
size-only rule reported one in 39-61% of 7-day trends. This one does in 4-5%,
and in up to about 7% for the other comparisons. The cost is sensitivity: a
true shift of one full SD is found by about 26% of 7-day trends and 75% of
28-day trends.

**Exceptions.** VO2 max keeps fixed thresholds (-1.0 and +1.75 mL/kg/min over
28 days), because the watch reports it in small weekly steps. Readiness and
the resting-HR baseline deviation score single days against your baseline, so
the size of a day's deviation is judged against ordinary day-to-day variation:

- **Readiness** labels a day only when it is at least 1 SD from your average.
  That is the rule from the first trial of HRV-guided training, which
  prescribed easy training or rest when morning HRV fell below the recent mean
  minus 1 SD
  ([Kiviniemi et al. 2007](https://doi.org/10.1007/s00421-007-0552-2)).
  Applying it to a composite of three signals is this project's choice, not a
  validated score: a review of 14 commercial readiness scores found that few
  publish evidence for theirs
  ([Doherty et al. 2025](https://doi.org/10.1515/teb-2025-0001)). Expect a
  label on roughly one day in four or five. A single day is weak evidence in
  any case; weekly averages follow training far better
  ([Plews et al. 2013](https://doi.org/10.1123/ijspp.8.6.688)).
- **Baseline deviation** needs 1.5 SD on two days running.

## Weight goal

`POST /health-weight-goal` and `GET /health-calories-burned` share the rules in
`api/weight_goal.py`.

- **What you burn** starts as the average of the watch's last 28 full days
  (at least 14). Reviews find watches often well off on calories, Garmin
  included ([Evenson et al. 2020](https://doi.org/10.1123/jmpb.2019-0035),
  [Fuller et al. 2020](https://doi.org/10.2196/18694)), so the range is wide.
  Without a watch it's the Mifflin-St Jeor resting rate
  ([Frankenfield 2013](https://doi.org/10.1016/j.clnu.2013.03.022)) times an
  activity level.
- **Your own data corrects it** once weigh-ins (12+) and complete food days
  (14+) cover the same 28 days or more: calories eaten minus what the weight
  trend says was stored. Shorter stretches are too noisy
  ([Hall & Chow 2011](https://doi.org/10.3945/ajcn.111.014399)). If the food
  logged is less than resting calories, it isn't used.
- **Rates** are 0.25-0.5% of body weight a week to gain ([Iraki et al. 2019](https://doi.org/10.3390/sports7070154),
  [Helms et al. 2023](https://doi.org/10.1186/s40798-023-00651-y)) and up to 0.7% to lose ([Garthe et al. 2011](https://doi.org/10.1123/ijsnem.21.2.97)).
- **Protein** is 1.6 g/kg with strength training ([Morton et al. 2018](https://doi.org/10.1136/bjsports-2017-097608)), 0.8 g/kg
  without.
- **It refuses** a goal to lose from or to a BMI under 18.5, and anyone under
  19. A loss target never goes under resting calories, or 1,500 kcal (male) or
  1,200 kcal (female).

## Endpoints

| Endpoint | What it answers |
|---|---|
| `GET /health-metric` | One metric over N days: latest, mean, min, max with dates, optional long-window mean |
| `GET /health-summary` | Snapshot of resting HR, sleep, HRV, stress and VO2 max in one call |
| `GET /health-trend` | Last N days (28 by default) vs the N days before, as increasing, decreasing, stable or inconclusive (VO2 max uses a 28-day window) |
| `GET /health-outliers` | Unusual individual days within a window |
| `GET /health-correlation` | Pearson correlation between two metrics, with its 95% interval, optionally testing day lags (e.g. stress today vs sleep in 3 days) |
| `GET /health-readiness` | Composite of resting HR, HRV and sleep score, each as a z-score against your previous 30 days, for the latest day that has all three (`is_stale` when that isn't today). HRV is the watch's overnight value at half weight, or a morning chest-strap reading at full weight when there's one today and 5+ earlier ones. `well_recovered` or `possible_incomplete_recovery` from 1 SD either way, otherwise `typical` |
| `GET /health-baseline-deviation` | Whether resting HR has stayed 1.5+ SD above your own baseline for 2+ days in a row, with respiration, steps and sleep score as context. The baseline ends two weeks before the tested days so a slow shift can't hide in it |
| `GET /health-drift` | Slow, multi-signal change: the last 7 days vs the 60 before, across resting HR, HRV, sleep score, steps and respiration |
| `GET /health-weekend-pattern` | Weekday vs weekend difference for a metric |
| `GET /health-sleep-regularity` | Consistency of sleep onset and wake times (SD in minutes), from intraday sleep stages |
| `GET /health-circadian-rhythm` | Interdaily Stability, Intradaily Variability and Relative Amplitude from 15-minute step data (Van Someren et al. 1999) |
| `GET /health-body-battery-cycle` | Overnight Body Battery charge rate vs daytime drain rate |
| `GET /health-body-battery-now` | The newest synced Body Battery level and its time |
| `GET /health-sleep-night` | The latest night in detail: score, stages in order, and Garmin's rating of each part of the score if the optional extractor stored it |
| `GET /health-calories-burned` | Calories burned on each of the last 7 days and today so far, against your average over 28 full days |
| `POST /health-weight-goal` | Daily calories and protein to gain, maintain or lose, with likely ranges. Stores nothing |
| `GET /health-threshold-count` | On how many days a metric met your own threshold (e.g. "resting HR at most 55") |
| `GET /health-active-rest-comparison` | An outcome (e.g. sleep score) on more-active vs less-active days, with an optional next-day lag |
| `GET /health-lifestyle-effects` | For each Garmin Connect lifestyle-journal behaviour (alcohol, caffeine, fasting, ...), next-night sleep score, HRV and resting HR after "yes" days vs "no" days. Unlogged days count in neither group; thin groups are reported as not analyzable or low-confidence, and results are corrected for how many behaviours you log |
| `GET /health-heart-rate-recovery` | Heart rate drop 60 seconds after peak effort in a recorded activity, or over the shorter window captured if the recording ends sooner |
| `GET /health-was-active-recently` | Whether a recorded activity overlaps the last N minutes (useful for home-automation rules) |
| `GET /health-data-summary` | Markdown document: daily table, trend and outlier summary, methodology notes |
| `GET /health-data-summary-pdf` | The same as a PDF (needs `GOTENBERG_URL`) |
| `GET /health-period-comparison` | Sleep score, HRV, resting HR and steps during a period (a note's `date` to `end_date`, or still under way) vs the 28 days before it, each judged as described above. Notes overlapping the window are returned with it |
| `POST /annotation`, `GET /annotations` | Log and list context notes ("travel week") in a `HealthAnnotations` measurement. Optional `end_date` (last day, inclusive) makes a note cover a period |
| `PATCH /annotation/{id}`, `DELETE /annotation/{id}` | Correct or remove a note, using its `id` from `GET /annotations`. An edit changes only the fields you send; moving a note to another day gives it a new `id` |
| `POST /heart-vitals` | Log a home blood-pressure reading (sitting or standing). If a reading of the other posture was logged within 15 minutes, also returns the orthostatic check: a drop of 20+ mmHg systolic or 10+ mmHg diastolic on standing (Freeman et al. 2011), and separately whether pulse rose 30+ bpm |
| `GET /heart-vitals-history` | Logged readings with their AHA/ACC category, and the category of the mean per posture (home-monitoring guidance judges the mean of several readings, not one) |
| `DELETE /heart-vitals/last`, `DELETE /heart-vitals/last-pair` | Remove a mistaken reading, or the last sitting + standing pair (only readings within 15 minutes of each other count as a pair; otherwise just the newest is removed) |
| `GET /health-morning-hrv` | lnRMSSD from short seated chest-strap recordings each morning (without the first minute and last 10 seconds; misread beats are found with [Lipponen & Tarvainen 2019](https://doi.org/10.1080/03091902.2019.1640306) and left out, and a recording with more than 5% is skipped), with the 7-day mean and CV once there are 3+ readings that week (Plews et al. 2014). Needs the R-R extractor |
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
