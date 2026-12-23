FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py db.py stats.py weight_goal.py rr_extractor.py sleep_scores.py ./
COPY statcheck ./statcheck

# uid 1000 is also garmin-grafana's appuser, which owns its token files: the
# optional R-R extractor reads them through a read-only mount.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin app
USER app

EXPOSE 8011
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fs http://localhost:8011/health || exit 1
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8011"]
