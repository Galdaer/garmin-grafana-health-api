FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py db.py ./

EXPOSE 8011
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fs http://localhost:8011/health || exit 1
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8011"]
