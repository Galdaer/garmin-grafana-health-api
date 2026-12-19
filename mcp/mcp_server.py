"""MCP server exposing garmin-grafana-health-api's read-only endpoints as tools.

Pulls the OpenAPI spec live from the running API at startup (not baked in),
so new endpoints there show up automatically on the next restart of this
wrapper, with no code change here. GET-only by design (see route_maps):
the API's write endpoints (annotations, blood-pressure logging and
deleting) are deliberately excluded, so a chat session can query wellness
data but never silently write to or delete from your database.

Transport: stdio by default (one process per MCP client session). Set
MCP_TRANSPORT=http to serve Streamable HTTP on MCP_HOST:MCP_PORT instead.
The HTTP transport has no authentication of its own, so keep it on your
LAN or behind an authenticating reverse proxy.
"""
import os

import httpx2
from fastmcp import FastMCP
from fastmcp.server.providers.openapi import MCPType, RouteMap

API_BASE_URL = os.environ.get("HEALTH_API_URL", "http://health-api:8011")
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MCP_PORT", "8012"))

client = httpx2.AsyncClient(base_url=API_BASE_URL, timeout=30.0)
spec = httpx2.get(f"{API_BASE_URL}/openapi.json", timeout=10.0).json()

mcp = FastMCP.from_openapi(
    openapi_spec=spec,
    client=client,
    name="garmin-grafana-health",
    route_maps=[
        RouteMap(methods=["GET"], mcp_type=MCPType.TOOL),
        RouteMap(methods=["POST", "PUT", "DELETE", "PATCH"], mcp_type=MCPType.EXCLUDE),
    ],
)

if __name__ == "__main__":
    if TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="http", host=HOST, port=PORT)
