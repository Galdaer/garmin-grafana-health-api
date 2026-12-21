"""MCP tool names and sign-in settings. FastMCP itself isn't needed: the
module imports it only when it builds the server."""

import importlib.util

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
