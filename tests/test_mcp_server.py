"""MCP tool names and sign-in settings. FastMCP itself isn't needed: the
module imports it only when it builds the server."""

import importlib.util
import sys
import types

import pytest

from conftest import REPO_ROOT

_spec = importlib.util.spec_from_file_location("stat_check_mcp_server", REPO_ROOT / "mcp" / "mcp_server.py")
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

FULL = {
    "MCP_OIDC_CONFIG_URL": "https://id.example.com/.well-known/openid-configuration",
    "MCP_OIDC_CLIENT_ID": "stat-check",
    "MCP_OIDC_CLIENT_SECRET": "test-only",
    "MCP_OIDC_ALLOWED_USERS": "me@example.com, abc-123",
    "MCP_PUBLIC_URL": "https://health.example.com/",
}


def _get(operation_id):
    return {"get": {"operationId": operation_id}}


def test_short_names_come_from_the_path():
    names = server.tool_names({"paths": {
        "/health-readiness": _get("get_health_readiness"),
        "/heart-vitals-history": _get("get_heart_vitals_history"),
        "/health-metrics/available": _get("list_available_metrics"),
        "/annotation": {"post": {"operationId": "create_annotation"}},
    }})
    assert names == {
        "get_health_readiness": "readiness",
        "get_heart_vitals_history": "heart_vitals_history",
        "list_available_metrics": "metrics_available",
    }


def test_clashing_short_name_keeps_its_operation_id():
    names = server.tool_names({"paths": {"/health-sleep": _get("a"), "/sleep": _get("b")}})
    assert names == {"a": "sleep", "b": "b"}


@pytest.mark.parametrize("key, expected", [("", {}), ("secret", {"X-API-Key": "secret"})])
def test_api_key_is_sent_to_the_api(monkeypatch, key, expected):
    sent = []

    def fake_get(url, headers, timeout):
        sent.append(headers)
        return types.SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: {"paths": {}}
        )

    fake_httpx2 = types.SimpleNamespace(
        get=fake_get, AsyncClient=lambda base_url, headers, timeout: sent.append(headers)
    )
    openapi = types.SimpleNamespace(
        MCPType=types.SimpleNamespace(EXCLUDE=0, TOOL=1), RouteMap=lambda **kwargs: kwargs
    )
    fastmcp = types.SimpleNamespace(FastMCP=types.SimpleNamespace(from_openapi=lambda **kwargs: kwargs))
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)
    monkeypatch.setitem(sys.modules, "fastmcp", fastmcp)
    monkeypatch.setitem(sys.modules, "fastmcp.server.providers.openapi", openapi)
    monkeypatch.setattr(server, "API_KEY", key)
    server.build_server({}, transport="stdio")
    assert sent == [expected, expected]


def test_wrong_api_key_is_explained(monkeypatch):
    refused = types.SimpleNamespace(get=lambda *a, **k: types.SimpleNamespace(status_code=401))
    monkeypatch.setitem(sys.modules, "httpx2", refused)
    monkeypatch.setitem(sys.modules, "fastmcp", types.SimpleNamespace(FastMCP=None))
    monkeypatch.setitem(
        sys.modules, "fastmcp.server.providers.openapi", types.SimpleNamespace(MCPType=None, RouteMap=None)
    )
    with pytest.raises(RuntimeError, match="HEALTH_API_KEY"):
        server.build_server({}, transport="stdio")


def test_no_settings_means_no_sign_in():
    assert server.oidc_settings({}) is None
    # compose passes unset variables as empty strings
    assert server.oidc_settings({key: "" for key in FULL}) is None


@pytest.mark.parametrize("key", sorted(FULL))
def test_partial_settings_refuse_to_start(key):
    with pytest.raises(RuntimeError, match=key):
        server.oidc_settings({**FULL, key: ""})


def test_settings():
    settings = server.oidc_settings({**FULL, "MCP_OIDC_SCOPES": "openid email"})
    assert settings["allowed_users"] == ["me@example.com", "abc-123"]
    assert settings["proxy"]["base_url"] == "https://health.example.com"
    assert settings["proxy"]["valid_scopes"] == ["openid", "email"]
    assert "https://claude.ai/api/mcp/auth_callback" in settings["proxy"]["allowed_client_redirect_uris"]


@pytest.mark.parametrize("claims, allowed", [
    ({"sub": "abc-123"}, True),
    ({"sub": "x", "email": "Me@Example.com", "email_verified": True}, True),
    ({"sub": "x", "email": "me@example.com", "email_verified": False}, False),
    ({"sub": "x", "email": "me@example.com"}, False),
    ({"sub": "x", "email": "other@example.com", "email_verified": True}, False),
    ({}, False),
    (None, False),
])
def test_allowed_users(claims, allowed):
    assert server.is_allowed_user(claims, ["me@example.com", "abc-123"]) is allowed


def test_star_allows_everyone_the_provider_does():
    assert server.is_allowed_user({"sub": "anyone"}, ["*"])


def test_google_is_asked_for_a_refresh_token_its_own_way():
    env = dict.fromkeys(server.OIDC_REQUIRED, "x")
    proxy = server.oidc_settings({**env, "MCP_OIDC_CONFIG_URL": "https://accounts.google.com/.well-known/openid-configuration"})["proxy"]
    assert proxy["extra_authorize_params"] == {"access_type": "offline", "prompt": "consent"}
    assert "offline_access" not in proxy["valid_scopes"]
    other = server.oidc_settings({**env, "MCP_OIDC_CONFIG_URL": "https://accounts.google.com.example.com/x"})["proxy"]
    assert other["extra_authorize_params"] is None
    assert "offline_access" in other["valid_scopes"]
