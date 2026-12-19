# garmin-grafana-health-api

Personal-baseline wellness analytics for [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) users, as a typed HTTP API and an MCP server for AI assistants.

garmin-grafana already stores your Garmin data in InfluxDB and charts it. This project answers questions about that data: is my resting heart rate trending up, how regular is my sleep, do I sleep better after active days, has anything shifted from my own normal? Every analysis compares you with **your own history**, using methods from the sport-science literature (Smallest Worthwhile Change, log-scale HRV, robust outlier scores).

> **Not medical advice.** This is a general wellness tool for looking at your own consumer-wearable data. It is not a medical device and does not diagnose, treat, prevent or predict any disease or condition. Wrist-sensor readings are estimates. If you're worried about your health, talk to a qualified clinician.

## What you get

- **18 read-only analysis endpoints**: trends, outliers, correlations (with day lags), readiness, baseline deviation, multi-signal drift, weekend patterns, sleep regularity, circadian rhythm, Body Battery charge vs drain, heart rate recovery and more. See [docs/ANALYTICS.md](docs/ANALYTICS.md).
- **A printable data summary** (markdown, or PDF via an optional [Gotenberg](https://gotenberg.dev) service) with a daily table, trend summary and methodology notes.
- **Context annotations** ("travel week", "new training plan") stored in InfluxDB, so Grafana can mark them on charts.
- **An MCP server** that turns every read-only endpoint into a tool for Claude, Open WebUI or any MCP client. It reads the API's OpenAPI spec at startup, so new endpoints appear as tools with no extra code. It never exposes the write endpoint.
- **Typed JSON** with data-quality flags (`is_stale`, `is_sparse`, `gap_days`) so an assistant doesn't report thin data with false confidence.

## Requirements

- A running garmin-grafana stack with **InfluxDB 1.x** (its default). InfluxDB 3 and the PostgreSQL backend aren't supported yet.
- Docker with Compose.

## Setup

1. Clone this repository next to your garmin-grafana folder.
2. Copy `.env.example` to `.env` and fill in the InfluxDB user and password from your garmin-grafana `compose.yml`, your time zone, and the name of garmin-grafana's Docker network (usually `<folder-name>_default`; check with `docker network ls`).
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
| `INFLUXDB_URL` | `http://influxdb:8086` | InfluxDB 1.x URL |
| `INFLUXDB_DB` | `GarminStats` | Database garmin-grafana writes to |
| `INFLUXDB_USER` / `INFLUXDB_PASSWORD` | empty | InfluxDB credentials |
| `HEALTH_METRICS_TZ` | `UTC` | IANA time zone used to group days |
| `GOTENBERG_URL` | empty | Enables `/health-data-summary-pdf` |

The API has no login of its own. The example compose file publishes it on `127.0.0.1` only. Keep it on your LAN or put it behind an authenticating reverse proxy.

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

The unit tests cover the statistics with stubbed dependencies, so they need no database.

## Related projects

- [garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana) collects the data this API reads.
- [garmin-grafana-mcp-server](https://github.com/ghighi3f/garmin-grafana-mcp-server) is an MCP server focused on training data (power, cycling dynamics, training load). It pairs well with this project's wellness and statistics tools.

## License

Dual licensed: [AGPL-3.0](LICENSE-AGPL) for open-source use, or a commercial license for closed-source or hosted use. See [LICENSE](LICENSE).

Garmin is a trademark of Garmin Ltd. This project isn't affiliated with or endorsed by Garmin.
