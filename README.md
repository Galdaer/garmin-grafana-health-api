# garmin-grafana-health-api

Personal-baseline wellness analytics for [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) users, as a typed HTTP API and an MCP server for AI assistants.

garmin-grafana already stores your Garmin data in InfluxDB or PostgreSQL and charts it. This project answers questions about that data: is my resting heart rate trending up, how regular is my sleep, do I sleep better after active days, has anything shifted from my own normal? Every analysis compares you with **your own history**, using methods from the sport-science literature (Smallest Worthwhile Change, log-scale HRV, robust outlier scores).

> **Not medical advice.** This is a general wellness tool for looking at your own consumer-wearable data. It is not a medical device and does not diagnose, treat, prevent or predict any disease or condition. Wrist-sensor readings are estimates. If you're worried about your health, talk to a qualified clinician.

## What you get

- **18 read-only analysis endpoints**: trends, outliers, correlations (with day lags), readiness, baseline deviation, multi-signal drift, weekend patterns, sleep regularity, circadian rhythm, Body Battery charge vs drain, heart rate recovery and more. See [docs/ANALYTICS.md](docs/ANALYTICS.md).
- **A printable data summary** (markdown, or PDF via an optional [Gotenberg](https://gotenberg.dev) service) with a daily table, trend summary and methodology notes.
- **Context annotations** ("travel week", "new training plan") stored in the same database, so Grafana can mark them on charts.
- **An MCP server** that turns every read-only endpoint into a tool for Claude, Open WebUI or any MCP client. It reads the API's OpenAPI spec at startup, so new endpoints appear as tools with no extra code. It never exposes the write endpoint.
- **Typed JSON** with data-quality flags (`is_stale`, `is_sparse`, `gap_days`) so an assistant doesn't report thin data with false confidence.

## Requirements

- A running garmin-grafana stack using **InfluxDB 1.x** (its default) or its **PostgreSQL** backend.
  InfluxDB 3 isn't supported: its open-source edition only answers queries over the last 72 hours, and every analysis here needs weeks of history.
- Docker with Compose.

## Setup

1. Clone this repository next to your garmin-grafana folder.
2. Copy `.env.example` to `.env` and fill in the database settings from your garmin-grafana `compose.yml` (the `INFLUXDB_*` ones, or `DATABASE_BACKEND=postgres` and the `POSTGRES_*` ones), your time zone, and the name of garmin-grafana's Docker network (usually `<folder-name>_default`; check with `docker network ls`).
3. Start the API:

   ```bash
   docker compose up -d --build health-api
   ```

4. Check it:

   ```bash
   curl "http://localhost:8011/health-metric?metric=restingHeartRate&days=7"
   ```

   Interactive docs are at `http://localhost:8011/docs`.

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
| `GOTENBERG_URL` | empty | Enables `/health-data-summary-pdf` |

The `POSTGRES_*` names and defaults are the same as garmin-grafana's, so you can copy them across. The API only reads garmin-grafana's tables; the annotation endpoint creates and writes its own `HealthAnnotations` table (or measurement, on InfluxDB).

To show annotations in Grafana, add an annotation query to a dashboard. On InfluxDB: `SELECT text FROM HealthAnnotations WHERE $timeFilter`. On PostgreSQL: `SELECT time, text FROM "HealthAnnotations" WHERE $__timeFilter(time)`.

The API has no login of its own. The example compose file publishes it on `127.0.0.1` only. Keep it on your LAN or put it behind an authenticating reverse proxy.

### Custom metrics

If you write other measurements to the same database (a smart scale, a blood pressure cuff), you can make them queryable like the built-in metrics. Put a Python module on the API's path and name it in `HEALTH_API_EXTENSION`:

```python
# my_metrics.py
EXTRA_METRICS = {
    "weight_kg": {"measurement": "ScaleStats"},  # field name = metric name
    "bp_systolic_sitting": {"measurement": "BloodPressure", "field": "systolic", "tags": {"posture": "sitting"}},
    "fat_to_muscle": {"measurement": "ScaleStats", "ratio": ("fat_pct", "muscle_pct")},
}
EXTRA_CADENCE_DAYS = {"ScaleStats": None, "BloodPressure": None}  # None = irregular, no gap checks
EXTRA_STALENESS_DAYS = {"ScaleStats": 14, "BloodPressure": 14}
EXTRA_SUMMARY_METRICS = ["weight_kg"]  # also shown in /health-summary
```

A tag filter keeps only points with those tag values, and a ratio divides the two fields' daily means. For deeper changes, a wrapper module can import `api`, add its own routes to `api.app`, and set `api.READINESS_HRV_OVERRIDE` to supply HRV from a better source than the watch, such as a morning chest-strap reading.

## Using it with an AI assistant (MCP)

### Claude Code or Claude Desktop (stdio)

Build the MCP image once:

```bash
docker build -t garmin-grafana-health-mcp ./mcp
```

Claude Code:

```bash
claude mcp add --transport stdio garmin-health -- \
  docker run --rm -i --network garmin-grafana_default \
  -e HEALTH_API_URL=http://garmin-grafana-health-api:8011 garmin-grafana-health-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "garmin-health": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--network", "garmin-grafana_default",
               "-e", "HEALTH_API_URL=http://garmin-grafana-health-api:8011",
               "garmin-grafana-health-mcp"]
    }
  }
}
```

### Over HTTP

```bash
docker compose --profile mcp-http up -d --build
```

This serves Streamable HTTP at `http://localhost:8012/mcp`. It has no authentication, so don't expose it to the internet.

### Open WebUI and other OpenAPI clients

Point an OpenAPI tool server at `http://<host>:8011/openapi.json`. No MCP server is needed.

## Development

```bash
pip install pytest
python -m pytest -q tests
```

The unit tests cover the statistics and the InfluxDB query building with stubbed dependencies, so they need no database.

To check the PostgreSQL backend against your own data, copy your InfluxDB into a scratch PostgreSQL database with garmin-grafana's `influxdb_to_postgres.py --verify`, run one API container per backend with the same `HEALTH_METRICS_TZ`, and compare every endpoint's JSON. Apart from `generated_at`, the only expected difference is annotation timestamps: PostgreSQL keeps microseconds where InfluxDB keeps nanoseconds.

## Related projects

- [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) collects the data this API reads.
- [garmin-grafana-mcp-server](https://github.com/ghighi3f/garmin-grafana-mcp-server) is an MCP server focused on training data (power, cycling dynamics, training load). It pairs well with this project's wellness and statistics tools.

## License

Dual licensed: [AGPL-3.0](LICENSE-AGPL) for open-source use, or a commercial license for closed-source or hosted use. See [LICENSE](LICENSE).

Garmin is a trademark of Garmin Ltd. This project isn't affiliated with or endorsed by Garmin.
