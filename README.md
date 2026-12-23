# Stat Check

**Run the numbers on yourself.** Self-hosted, personal-baseline health analytics as a typed HTTP API and an MCP server for AI assistants.

Stat Check reads health data you already collect at home. Today that means wearable data from [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) (InfluxDB or PostgreSQL), plus blood pressure you log yourself; other sources plug in as connectors. It answers questions about that data: is my resting heart rate trending up, how regular is my sleep, do I sleep better after active days, has anything shifted from my own normal? Every analysis compares you with **your own history**, using methods from the research literature (Smallest Worthwhile Change with confidence intervals, log-scale HRV, robust outlier scores), and says "inconclusive" when your data can't settle the question.

![Claude answering "Is my resting heart rate trending up, and do I sleep better after active days?" through the MCP server](docs/images/claude-terminal.gif)

*Demo data, not a real person's: see [Trying it without a Garmin account](#trying-it-without-a-garmin-account).*

> **Not medical advice.** This is a general wellness tool for looking at your own consumer-wearable data. It is not a medical device and does not diagnose, treat, prevent or predict any disease or condition. Wrist-sensor readings are estimates. If you're worried about your health, talk to a qualified clinician.

## What you get

- **27 read-only analysis endpoints**: trends, outliers, correlations (with day lags), lifestyle-journal effects (does alcohol or caffeine change your next night?), before-vs-during comparisons for a noted period (did the holiday change anything?), readiness, baseline deviation, multi-signal drift, weekend patterns, sleep regularity, circadian rhythm, Body Battery now and charge vs drain, last night's sleep in detail, calories burned vs your usual, heart rate recovery and more. See [docs/ANALYTICS.md](docs/ANALYTICS.md).
- **A weight goal** (gain, maintain or lose): daily calories and protein from published rules, starting from what your watch says you burn and corrected by your own weigh-ins and food once there are enough, always with a likely range. See [Setting a weight goal](#setting-a-weight-goal).
- **Home blood-pressure logging** with AHA/ACC categories and a sit-then-stand orthostatic check. Logged readings become metrics like any other (`bp_systolic_sitting`, ...).
- **Chest-strap HRV**, if you record with an ECG strap such as the Garmin HRM-200: morning lnRMSSD (which then feeds readiness), Sample Entropy and DFA alpha1 from beat-to-beat R-R intervals. An optional extractor fetches those, since garmin-grafana doesn't store them.
- **A printable data summary** (markdown, or PDF via an optional [Gotenberg](https://gotenberg.dev) service) with a daily table, trend summary and methodology notes.
- **Context annotations** ("travel week", "new training plan") stored in the same database, so Grafana can mark them on charts. A note can cover a period (`end_date`), and `/health-period-comparison` then compares that period with the weeks before it.

  ![A Grafana chart of resting heart rate, overnight HRV and sleep score with a "Travel week (conference)" annotation](docs/images/grafana-annotation.png)
- **An MCP server** that turns every read-only endpoint into a tool for Claude, Open WebUI or any MCP client. It reads the API's OpenAPI spec at startup, so new endpoints appear as tools with no extra code. It never exposes the write or delete endpoints. Tools have short names such as `readiness`, `trend` and `sleep_regularity`.
- **Typed JSON** with data-quality flags (`is_stale`, `is_sparse`, `gap_days`) so an assistant doesn't report thin data with false confidence.

## Requirements

- A running garmin-grafana stack using **InfluxDB 1.x** (its default) or its **PostgreSQL** backend.
  InfluxDB 3 isn't supported: its open-source edition only answers queries over the last 72 hours, and every analysis here needs weeks of history.
- Docker with Compose.

## Setup

1. Clone this repository next to your garmin-grafana folder.
2. Copy `.env.example` to `.env` and fill in the database settings from your garmin-grafana `compose.yml` (the `INFLUXDB_*` ones, or `DATABASE_BACKEND=postgres` and the `POSTGRES_*` ones), your time zone, and the name of garmin-grafana's Docker network (usually `<folder-name>_default`; check with `docker network ls`).
3. Start the API. This pulls the published image (amd64 or arm64); pin a release with `STAT_CHECK_VERSION=0.5.0` in `.env`.

   ```bash
   docker compose pull health-api
   docker compose up -d health-api
   ```

   To build from source instead: `docker compose up -d --build health-api`.

4. Check it:

   ```bash
   curl "http://localhost:8011/health-metric?metric=restingHeartRate&days=7"
   ```

   Interactive docs are at `http://localhost:8011/docs`.

### Chest-strap HRV (optional)

garmin-grafana stores each activity's smoothed heart rate, not the beat-to-beat R-R intervals a chest strap records. The R-R extractor fills that gap: every 30 minutes it downloads new activities' original FIT files with garmin-grafana's own Garmin Connect tokens and stores their R-R intervals in `HRV_RR_Intervals`.

1. Set `GARMIN_TOKENS_PATH` in `.env` to garmin-grafana's token folder (the one mounted at `/home/appuser/.garminconnect` in its compose file).
2. Start it:

   ```bash
   docker compose --profile chest-strap pull rr-extractor
   docker compose --profile chest-strap up -d rr-extractor
   ```

It mounts the tokens read-only and never refreshes them, so it can't interfere with garmin-grafana's login: when the token is about to expire it waits for garmin-grafana to refresh it. Each activity is downloaded once; wrist-only recordings are noted in `HRV_RR_Checked` and skipped after that. For a morning HRV reading, record a 3-5 minute seated activity with the strap soon after waking, about three mornings a week.

### Sleep score ratings (optional)

`/health-sleep-night` shows last night's score and stages from what garmin-grafana already stores. Garmin also rates each part of the score (time asleep, deep, REM, stress, wake-ups, restlessness) and says how much sleep you needed. The service above fetches those too, one request per new night, into `SleepScoreParts`. You don't need a chest strap for it: start the same `chest-strap` profile. `SLEEP_PARTS_INTERVAL_MINUTES=0` turns it off.

### Setting a weight goal

`POST /health-weight-goal` answers with daily calories and protein. Nothing is stored; it's a POST so your details stay out of the URL.

```bash
curl -X POST http://localhost:8011/health-weight-goal -H 'Content-Type: application/json' \
  -d '{"kind": "gain", "rate_pct_per_week": 0.25, "sex": "female", "birth_year": 1990, "height": 170, "strength_training": true}'
```

It uses kilograms and centimetres, or pounds and inches with `"units": "imperial"`. Weigh-ins come from Garmin Connect if you have a scale there; otherwise send your own as `"weigh_ins": [{"date": "2026-12-20", "weight": 65.2}]`. Send complete days of eating as `"food_days": [{"date": "2026-12-20", "kcal": 2300}]` and, after about four weeks of both, your own results correct the estimate. The rules and studies behind it are in [docs/ANALYTICS.md](docs/ANALYTICS.md#weight-goal).

It's for healthy adults. It won't set a goal to lose weight from or to an underweight BMI, and it isn't for pregnancy, eating disorders or any condition that changes what you should eat.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_BACKEND` | `influxdb` | `influxdb` or `postgres`, matching garmin-grafana's setting |
| `INFLUXDB_URL` | `http://influxdb:8086` | InfluxDB 1.x URL |
| `INFLUXDB_DB` | `GarminStats` | Database garmin-grafana writes to |
| `INFLUXDB_USER` / `INFLUXDB_PASSWORD` | empty | InfluxDB credentials |
| `POSTGRES_HOST` / `POSTGRES_PORT` | `postgres` / `5432` | PostgreSQL server |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` | `garmin` / empty | PostgreSQL credentials |
| `POSTGRES_DATABASE` | `garmin_stats` | Database garmin-grafana writes to |
| `POSTGRES_SSLMODE` | `prefer` | libpq `sslmode` |
| `HEALTH_METRICS_TZ` | `UTC` | IANA time zone used to group days |
| `HEALTH_API_KEY` | empty | When set, every request except `/health` needs this key |
| `GOTENBERG_URL` | empty | Enables `/health-data-summary-pdf` |
| `STAT_CHECK_VERSION` | `latest` | Image tag the compose file pulls, e.g. `0.5.0` |
| `GARMIN_TOKENS_PATH` | `../garmin-grafana/garminconnect-tokens` | R-R extractor: garmin-grafana's token folder (mounted read-only) |
| `RR_EXTRACT_INTERVAL_MINUTES` | `30` | R-R extractor: how often to look for new activities; `0` = only on `POST /extract-rr/{id}` |
| `RR_EXTRACT_LOOKBACK_DAYS` / `RR_EXTRACT_RETRY_HOURS` | `7` / `6` | R-R extractor: how far back to look, and when to retry a failed download |

The `POSTGRES_*` names and defaults are the same as garmin-grafana's, so you can copy them across. The API only reads garmin-grafana's tables. It writes its own: `HealthAnnotations` (annotations), `HeartVitalsManual` (blood pressure) and, from the extractor, `HRV_RR_Intervals` and `HRV_RR_Checked`. On PostgreSQL these use garmin-grafana's table layout, so its migration and dashboards treat them like any other.

To fix or remove a note, find its `id` and use it (add `-H "X-API-Key: <key>"` if you set one):

```bash
curl "http://localhost:8011/annotations?days=30"
curl -X PATCH http://localhost:8011/annotation/<id> -H "Content-Type: application/json" -d '{"text": "Travel week", "end_date": "2026-12-20"}'
curl -X DELETE http://localhost:8011/annotation/<id>
```

An edit changes only what you send. `"end_date": null` turns a note about a period into a single-day one.

To show annotations in Grafana, add an annotation query to a dashboard. On InfluxDB: `SELECT text FROM HealthAnnotations WHERE $timeFilter`. On PostgreSQL: `SELECT time, text FROM "HealthAnnotations" WHERE $__timeFilter(time)`.

The example compose file publishes the API on `127.0.0.1` only. If anything else can reach it, set `HEALTH_API_KEY` (for example the output of `openssl rand -hex 32`): every request except the `/health` liveness check then needs that key, in an `X-API-Key` header or as `Authorization: Bearer <key>`. That covers reading, logging and deleting, and also the `/docs` page, which a browser can't open without the header. Give the MCP server the same `HEALTH_API_KEY`. The key travels unencrypted over plain HTTP, so use a reverse proxy with HTTPS beyond your own LAN.

### Custom metrics

If you write other measurements to the same database (a smart scale, say), you can make them queryable like the built-in metrics. Put a Python module on the API's path and name it in `HEALTH_API_EXTENSION`:

```python
# my_metrics.py
EXTRA_METRICS = {
    "weight_kg": {"measurement": "ScaleStats"},  # field name = metric name
    "left_arm_systolic": {"measurement": "BP", "field": "systolic", "tags": {"arm": "left"}},
    "fat_to_muscle": {"measurement": "ScaleStats", "ratio": ("fat_pct", "muscle_pct")},
}
EXTRA_CADENCE_DAYS = {"ScaleStats": None, "BP": None}  # None = irregular, no gap checks
EXTRA_STALENESS_DAYS = {"ScaleStats": 14, "BP": 14}
EXTRA_SUMMARY_METRICS = ["weight_kg"]  # also shown in /health-summary
```

A tag filter keeps only points with those tag values, and a ratio divides the two fields' daily means. For deeper changes, a wrapper module can import `api` and add its own routes to `api.app`.

## Using it with an AI assistant (MCP)

### Claude Code or Claude Desktop (stdio)

Uses the published image `ghcr.io/galdaer/stat-check-mcp` (or build your own with `docker build -t stat-check-mcp ./mcp` and use that name below).

Claude Code:

```bash
claude mcp add --transport stdio stat-check -- \
  docker run --rm -i --network garmin-grafana_default \
  -e HEALTH_API_URL=http://stat-check-api:8011 ghcr.io/galdaer/stat-check-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "stat-check": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--network", "garmin-grafana_default",
               "-e", "HEALTH_API_URL=http://stat-check-api:8011",
               "ghcr.io/galdaer/stat-check-mcp"]
    }
  }
}
```

### Over HTTP

```bash
docker compose --profile mcp-http up -d --build
```

This serves Streamable HTTP at `http://localhost:8012/mcp`. It has no authentication by default, so don't expose it to the internet without the sign-in below.

#### Signing in with OIDC (optional)

To reach the server from outside your network, for example as a custom connector in Claude, put it behind an HTTPS reverse proxy and have it sign users in with your own OpenID Connect provider (Authelia, Authentik, Keycloak, Google, ...).

1. Register a confidential client with your provider, with the redirect URI `https://<your public address>/auth/callback`.
2. Set these in `.env`. The server refuses to start if only some are set.

   | Setting | Value |
   |---|---|
   | `MCP_PUBLIC_URL` | The server's public address, such as `https://health.example.com` |
   | `MCP_OIDC_CONFIG_URL` | Your provider's discovery document, ending in `/.well-known/openid-configuration` |
   | `MCP_OIDC_CLIENT_ID`, `MCP_OIDC_CLIENT_SECRET` | From step 1 |
   | `MCP_OIDC_ALLOWED_USERS` | Who may read your data: subject IDs or emails, comma-separated |

3. Restart it, then add `https://<your public address>/mcp` to your client.

An email matches only if your provider's ID token includes it and marks it verified; some providers leave it out. If you're refused, the server's log shows your subject ID, which you can add to the list instead. `*` lets in everyone your provider can sign in, so use it only with a provider that is yours alone.

`MCP_OIDC_SCOPES` replaces the default scopes (`openid profile email offline_access`, without the last for Google, which rejects it). `MCP_OIDC_REDIRECT_URIS` replaces the MCP clients allowed to receive a sign-in, by default Claude and apps on your own computer.

**Testing your provider.** The automated tests sign in through Keycloak and Dex, and Authelia is used daily. Google, Authentik and others haven't been tried. You can test one from your own computer, with no public address or reverse proxy, because providers generally allow `http://localhost`:

1. Add `http://localhost:8012/auth/callback` as a redirect URI on the client you registered.
2. Set `MCP_PUBLIC_URL=http://localhost:8012` and the other settings in `.env`, then run `docker compose --profile mcp-http up -d`.
3. Run `npx @modelcontextprotocol/inspector`, choose Streamable HTTP, enter `http://localhost:8012/mcp` and connect. After you sign in, the tools should be listed.
4. Take your address off `MCP_OIDC_ALLOWED_USERS`, put another there, and restart the server. You should now be refused.

Please [open an issue](https://github.com/Galdaer/stat-check/issues) to say how it went, whichever provider it was.

This protects the MCP server only. To protect the API on port 8011 as well, set `HEALTH_API_KEY` (see [Setup](#setup)).

### Open WebUI and other OpenAPI clients

Point an OpenAPI tool server at `http://<host>:8011/openapi.json`. No MCP server is needed. If you set `HEALTH_API_KEY`, enter it as the bearer token.

## Trying it without a Garmin account

`demo/generate_demo_data.py` writes 91 days of made-up data in garmin-grafana's InfluxDB layout. It has patterns for the analyses to find: resting heart rate slowly improves, a travel week 18 to 24 days ago raises resting HR and lowers HRV and sleep scores, sleep is better after active days, and a lifestyle journal shows worse sleep after alcohol (morning caffeine makes no difference). It needs only the Python standard library.

1. Start a throwaway InfluxDB on a network named like garmin-grafana's, under the name `influxdb`, so the defaults in `.env.example` reach it:

   ```bash
   docker network create garmin-grafana_default
   docker run -d --name demo-influx --network garmin-grafana_default --network-alias influxdb \
     -p 127.0.0.1:8086:8086 -e INFLUXDB_DB=GarminStats influxdb:1.8
   python3 demo/generate_demo_data.py --influx-url http://localhost:8086 --tz America/Chicago
   ```

2. Copy `.env.example` to `.env`, set `HEALTH_METRICS_TZ=America/Chicago`, and empty `INFLUXDB_USER` and `INFLUXDB_PASSWORD` (the demo database has no login).
3. Start the API as in [Setup](#setup) and try `http://localhost:8011/health-lifestyle-effects`.

To remove it all afterwards: `docker compose down`, `docker rm -f -v demo-influx` and `docker network rm garmin-grafana_default`.

The images in this README came from this generator's data, with the API, the MCP server and a real Claude session:

![The same answer laid out as a chat](docs/images/claude-chat.png)

## Development

```bash
pip install pytest
python -m pytest -q tests
```

The unit tests cover the statistics and the InfluxDB query building with stubbed dependencies, so they need no database. A second suite runs the real FastAPI app against a fake database, checking routes, validation and the OpenAPI spec:

```bash
pip install -r api/requirements.txt httpx2
python -m pytest -q tests_http
```

A third loads the demo data into a real InfluxDB and a real PostgreSQL and checks that every endpoint gives the same answer on both. It makes its own databases and drops them afterwards, but use throwaway servers anyway:

```bash
docker run -d --rm -p 8086:8086 influxdb:1.8
docker run -d --rm -p 5432:5432 -e POSTGRES_USER=garmin -e POSTGRES_PASSWORD=test -e POSTGRES_DB=garmin_stats postgres:16-alpine
POSTGRES_PASSWORD=test python -m pytest -q tests_db
```

The last one signs in to the MCP server through real identity providers (Keycloak and Dex), which it starts in Docker:

```bash
pip install -r mcp/requirements.txt
python -m pytest -q tests_oidc
```

All four run on every push, and a release is published only if they pass.

`requirements.txt` in `api/` and `mcp/` lists the exact version of every package, so a release can be rebuilt as it was. After changing a `requirements.in`, regenerate it with Python 3.12: `pip-compile --strip-extras --annotation-style=line requirements.in`.

## Contributing

Contributions are welcome, especially connectors for sources I don't use and so can't test. Stat Check is developed against garmin-grafana; everything else needs someone who owns the device or app. Some that would fit:

- **Other wearables and rings**: Oura, Whoop, Fitbit, Polar, Coros, Withings, Apple Health (via an export or a sync app), Samsung Health, Google Health Connect.
- **Nutrition**: daily intake from apps such as Cronometer, MyFitnessPal or Mealie, so food can be correlated with sleep and recovery.
- **Other measurements**: smart scales, continuous glucose monitors, blood-pressure cuffs that sync on their own.

How a connector fits in:

- **Data already in your database** (another tool writes it): register it with the extension module (`HEALTH_API_EXTENSION`, see [Custom metrics](#custom-metrics)). No code in this repo needed, but a documented example is still a welcome pull request.
- **Data fetched from an app or device**: [`api/rr_extractor.py`](api/rr_extractor.py) is the existing example. Write through `db.write_points` so both database backends work, use your own measurement (never garmin-grafana's), make re-runs safe so a repeated fetch doesn't duplicate data, and for daily values mark days you can't fully account for instead of writing a low number.
- Add unit tests with the app's API stubbed, and say in the pull request which real account or device you checked it against.

Questions, ideas and "how does this work?" belong in [Discussions](https://github.com/Galdaer/stat-check/discussions); keep Issues for bugs. Bug reports with the endpoint, the query and what you expected are just as useful. Please leave out real health values you don't want public; the [demo data](#trying-it-without-a-garmin-account) can usually reproduce a problem.

Because Stat Check is dual licensed, by submitting a contribution you agree it may be distributed under both the AGPL-3.0 and the commercial license.

## Related projects

- [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) collects the data this API reads.
- [garmin-grafana-mcp-server](https://github.com/ghighi3f/garmin-grafana-mcp-server) is an MCP server focused on training data (power, cycling dynamics, training load). It pairs well with this project's wellness and statistics tools.

## License

Dual licensed: [AGPL-3.0](LICENSE-AGPL) for open-source use, or a commercial license for closed-source or hosted use. See [LICENSE](LICENSE).

Garmin is a trademark of Garmin Ltd. This project isn't affiliated with or endorsed by Garmin.
