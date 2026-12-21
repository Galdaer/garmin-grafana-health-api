"""The FastAPI app, its optional API key and its error handling. Every other
module here registers its endpoints on this app."""

import hmac
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import db

# Optional. When set, every request except /health must carry it (see
# require_api_key).
API_KEY = os.environ.get("HEALTH_API_KEY", "").strip()
app = FastAPI(
    title="Stat Check",
    version="0.3.0",
    description=(
        "Personal-baseline wellness analytics over the database written by garmin-grafana. "
        "Not a medical device; does not diagnose, treat or predict any condition."
    ),
    # operationId = the Python function name (e.g. get_health_readiness),
    # which keeps the MCP tool names generated from this spec short.
    generate_unique_id_function=lambda route: route.name,
)


@app.exception_handler(db.DatabaseError)
def database_error_handler(_request: Request, exc: db.DatabaseError):
    return JSONResponse(status_code=502, content={"detail": exc.detail})


def has_api_key(headers) -> bool:
    """Whether a request carries HEALTH_API_KEY, as "X-API-Key: <key>" or
    "Authorization: Bearer <key>". Always true when no key is configured."""
    if not API_KEY:
        return True
    scheme, _, token = headers.get("authorization", "").partition(" ")
    given = headers.get("x-api-key") or (token.strip() if scheme.lower() == "bearer" else "")
    # As bytes: compare_digest refuses non-ASCII str.
    return hmac.compare_digest(given.encode(), API_KEY.encode())


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """Covers every route, the OpenAPI spec and docs included. /health stays
    open for container health checks; it returns no health data."""
    if request.url.path != "/health" and not has_api_key(request.headers):
        return JSONResponse(status_code=401, content={"detail": "Missing or wrong API key (X-API-Key header)."})
    return await call_next(request)
