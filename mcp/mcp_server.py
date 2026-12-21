"""MCP server exposing Stat Check's read-only endpoints as tools.

Pulls the OpenAPI spec live from the running API at startup (not baked in),
so new endpoints there show up automatically on the next restart of this
wrapper, with no code change here. GET-only by design (see route_maps):
the API's write endpoints (annotations, blood-pressure logging and
deleting) are deliberately excluded, so a chat session can query wellness
data but never silently write to or delete from your database.

Transport: stdio by default (one process per MCP client session). Set
MCP_TRANSPORT=http to serve Streamable HTTP on MCP_HOST:MCP_PORT instead.
The HTTP transport has no sign-in unless the MCP_OIDC_* settings are given
(see oidc_settings), so without them keep it on your own machine or LAN.
"""
import logging
import os
from urllib.parse import urlsplit

API_BASE_URL = os.environ.get("HEALTH_API_URL", "http://health-api:8011")
# Needed only when the API was given the same HEALTH_API_KEY.
API_KEY = os.environ.get("HEALTH_API_KEY", "").strip()
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MCP_PORT", "8012"))

logger = logging.getLogger("stat-check-mcp")

# All of these, or none: a half-configured server must not start, because it
# would serve health data without the sign-in its owner thinks is there.
OIDC_REQUIRED = (
    "MCP_OIDC_CONFIG_URL",
    "MCP_OIDC_CLIENT_ID",
    "MCP_OIDC_CLIENT_SECRET",
    "MCP_OIDC_ALLOWED_USERS",
    "MCP_PUBLIC_URL",
)
OIDC_DEFAULT_SCOPES = "openid profile email offline_access"
# Google refuses the offline_access scope. It gives a refresh token, without
# which users must sign in again every hour, only for these parameters.
GOOGLE_HOST = "accounts.google.com"
GOOGLE_SCOPES = "openid profile email"
GOOGLE_AUTHORIZE_PARAMS = {"access_type": "offline", "prompt": "consent"}
# Where a sign-in may send its result: Claude's connectors, and MCP clients
# running on the user's own computer.
OIDC_DEFAULT_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback "
    "https://claude.com/api/mcp/auth_callback "
    "http://localhost:* http://127.0.0.1:*"
)


def _words(value: str) -> list[str]:
    """Items separated by spaces or commas."""
    return value.replace(",", " ").split()


def tool_names(spec: dict) -> dict[str, str]:
    """operationId -> short tool name for each GET path: /health-readiness
    becomes "readiness" rather than get_health_readiness. Derived from the
    path, so new endpoints need no change here. If two paths shorten to the
    same name, the later one keeps its operationId."""
    names: dict[str, str] = {}
    for path, operations in spec["paths"].items():
        if "get" not in operations:
            continue
        operation_id = operations["get"]["operationId"]
        name = path.strip("/").removeprefix("health-").replace("/", "_").replace("-", "_")
        names[operation_id] = operation_id if name in names.values() else name
    return names


def oidc_settings(env) -> dict | None:
    """The sign-in settings from the environment, or None when none are set."""
    values = {key: env.get(key, "").strip() for key in OIDC_REQUIRED}
    if not any(values.values()):
        return None
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError("Sign-in is only partly configured. Also set: " + ", ".join(missing))
    google = urlsplit(values["MCP_OIDC_CONFIG_URL"]).hostname == GOOGLE_HOST
    return {
        "allowed_users": _words(values["MCP_OIDC_ALLOWED_USERS"]),
        "proxy": {
            "config_url": values["MCP_OIDC_CONFIG_URL"],
            "client_id": values["MCP_OIDC_CLIENT_ID"],
            "client_secret": values["MCP_OIDC_CLIENT_SECRET"],
            "base_url": values["MCP_PUBLIC_URL"].rstrip("/"),
            # Every OIDC provider issues a signed ID token, while access
            # tokens are often opaque (Authelia, Google) and can't be checked.
            "verify_id_token": True,
            # Some providers reject the resource parameter (Authelia answers
            # invalid_target), and the ID token check doesn't need it.
            "forward_resource": False,
            "required_scopes": ["openid"],
            "valid_scopes": _words(env.get("MCP_OIDC_SCOPES") or (GOOGLE_SCOPES if google else OIDC_DEFAULT_SCOPES)),
            "extra_authorize_params": GOOGLE_AUTHORIZE_PARAMS if google else None,
            "allowed_client_redirect_uris": _words(env.get("MCP_OIDC_REDIRECT_URIS") or OIDC_DEFAULT_REDIRECTS),
        },
    }


def is_allowed_user(claims: dict | None, allowed_users: list[str]) -> bool:
    """Whether the signed-in user is on the list, by subject ID or by email.
    An email counts only when the provider says it verified it: otherwise a
    user could claim someone else's address. "*" allows every user the
    provider lets sign in."""
    if "*" in allowed_users:
        return True
    claims = claims or {}
    if claims.get("sub") and claims["sub"] in allowed_users:
        return True
    email = claims.get("email")
    return bool(
        email and claims.get("email_verified") is True and email.lower() in {user.lower() for user in allowed_users}
    )


def build_auth(settings: dict):
    from fastmcp.server.auth.oidc_proxy import OIDCProxy

    allowed_users = settings["allowed_users"]
    scopes = settings["proxy"]["valid_scopes"]

    class AllowlistOIDCProxy(OIDCProxy):
        """OIDCProxy accepts anyone the provider can sign in, which for a
        public provider such as Google is everyone."""

        async def authorize(self, client, params):
            """Ask the provider for every configured scope, whatever the
            client asked for. A client may ask for none or just "openid", and
            then the provider sends no email to check against the list, and
            no refresh token."""
            asked = params.scopes or []
            params = params.model_copy(update={"scopes": [*asked, *(s for s in scopes if s not in asked)]})
            return await super().authorize(client, params)

        async def load_access_token(self, token: str):
            access = await super().load_access_token(token)
            if access is None or is_allowed_user(access.claims, allowed_users):
                return access
            # The subject ID is what to add to the list, so log it.
            logger.warning("Refused a user not in MCP_OIDC_ALLOWED_USERS: sub=%s", (access.claims or {}).get("sub"))
            return None

    return AllowlistOIDCProxy(**settings["proxy"])


def build_server(env=os.environ, transport: str = TRANSPORT):
    # Imported here so the unit tests can load this file without FastMCP.
    import httpx2
    from fastmcp import FastMCP
    from fastmcp.server.providers.openapi import MCPType, RouteMap

    # stdio is one local process with nothing to sign in to.
    settings = oidc_settings(env) if transport != "stdio" else None
    headers = {"X-API-Key": API_KEY} if API_KEY else {}
    response = httpx2.get(f"{API_BASE_URL}/openapi.json", headers=headers, timeout=10.0)
    if response.status_code == 401:
        raise RuntimeError("The API refused the request: set HEALTH_API_KEY to the same value as the API's")
    response.raise_for_status()
    spec = response.json()
    return FastMCP.from_openapi(
        openapi_spec=spec,
        client=httpx2.AsyncClient(base_url=API_BASE_URL, headers=headers, timeout=30.0),
        name="stat-check",
        mcp_names=tool_names(spec),
        route_maps=[
            # The API's liveness check, not health data.
            RouteMap(pattern=r"^/health$", mcp_type=MCPType.EXCLUDE),
            RouteMap(methods=["GET"], mcp_type=MCPType.TOOL),
            RouteMap(methods=["POST", "PUT", "DELETE", "PATCH"], mcp_type=MCPType.EXCLUDE),
        ],
        auth=build_auth(settings) if settings else None,
    )


if __name__ == "__main__":
    server = build_server()
    if TRANSPORT == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport="http", host=HOST, port=PORT)
