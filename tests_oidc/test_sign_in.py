"""Sign in to the MCP server the way a client does, through real identity
providers running in Docker: register, approve, log in on the provider's own
page, trade the code for a token, call a tool, refresh the token.

The providers were picked for how they differ. Keycloak's access tokens are
JWTs, and it knows users whose email isn't verified. Dex is minimal, and its
subject IDs are opaque strings unrelated to the user name.

Needs Docker and mcp/requirements.txt: python -m pytest tests_oidc
To try a provider that can't run here, such as Google, see "Testing your
provider" in the README."""

import base64
import hashlib
import html
import http.cookiejar
import http.server
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx2
import pytest

ROOT = Path(__file__).resolve().parents[1]
CLIENT_REDIRECT = "http://localhost:5599/callback"
PASSWORD = "password"  # made-up users in throwaway containers
# The hash of that password from Dex's own example configuration.
PASSWORD_HASH = "$2a$10$2b2cU8CPhOTaGrs1HRQuAueS7JTT5ZHsHSzYiFPm1leZck7Mc8T4W"
SPEC = {
    "openapi": "3.1.0", "info": {"title": "fake", "version": "1"},
    "paths": {"/health-readiness": {"get": {
        "operationId": "get_health_readiness", "summary": "Readiness",
        "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {"type": "object"}}}}}}}},
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(url, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if httpx2.get(url, timeout=3).status_code < 500:
                return
        except httpx2.HTTPError:
            pass
        time.sleep(0.5)
    raise TimeoutError(url)


@pytest.fixture(scope="module")
def health_api():
    """Stands in for the Stat Check API: one endpoint and its spec."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(SPEC if self.path == "/openapi.json" else {"interpretation": "typical"}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def keycloak(port, callback):
    user = lambda name, verified: {  # noqa: E731
        "username": name, "enabled": True, "email": f"{name}@example.com", "emailVerified": verified,
        "firstName": name, "lastName": "Test", "credentials": [{"type": "password", "value": PASSWORD, "temporary": False}],
        "realmRoles": ["offline_access"]}
    config = {
        "realm": "test", "enabled": True, "sslRequired": "none",
        "clients": [{"clientId": "stat-check", "secret": "test-only-secret", "enabled": True, "protocol": "openid-connect",
                     "standardFlowEnabled": True, "publicClient": False, "redirectUris": [callback]}],
        "users": [user("allowed", True), user("stranger", True), user("unverified", False)],
    }
    return {
        "image": "quay.io/keycloak/keycloak:26.4", "file": "/opt/keycloak/data/import/test-realm.json", "config": config,
        "args": ["start-dev", "--import-realm"], "container_port": 8080,
        "config_url": f"http://localhost:{port}/realms/test/.well-known/openid-configuration",
    }


def dex(port, callback):
    user = lambda name: {"email": f"{name}@example.com", "hash": PASSWORD_HASH, "username": name, "userID": f"id-{name}"}  # noqa: E731
    config = {  # YAML, of which JSON is a subset
        "issuer": f"http://localhost:{port}/dex", "storage": {"type": "memory"}, "web": {"http": "0.0.0.0:5556"},
        "oauth2": {"skipApprovalScreen": True}, "enablePasswordDB": True,
        "staticClients": [{"id": "stat-check", "secret": "test-only-secret", "name": "Stat Check", "redirectURIs": [callback]}],
        "staticPasswords": [user("allowed"), user("stranger")],
    }
    return {
        "image": "ghcr.io/dexidp/dex:v2.44.0", "file": "/etc/dex/test.yaml", "config": config,
        "args": ["dex", "serve", "/etc/dex/test.yaml"], "container_port": 5556,
        "config_url": f"http://localhost:{port}/dex/.well-known/openid-configuration",
    }


@pytest.fixture(scope="module", params=[keycloak, dex], ids=["keycloak", "dex"])
def server(request, tmp_path_factory, health_api):
    """A provider, and the MCP server set up to sign users in through it."""
    folder = tmp_path_factory.mktemp("oidc")
    port, mcp_port = free_port(), free_port()
    public_url = f"http://localhost:{mcp_port}"
    provider = request.param(port, f"{public_url}/auth/callback")
    config = folder / "config"
    config.write_text(json.dumps(provider["config"]))
    config.chmod(0o644)
    container = subprocess.run(
        ["docker", "run", "-d", "--rm", "-p", f"127.0.0.1:{port}:{provider['container_port']}",
         "-v", f"{config}:{provider['file']}:ro", provider["image"], *provider["args"]],
        check=True, capture_output=True, text=True).stdout.strip()
    log = open(folder / "mcp.log", "w+")
    process = None
    try:
        wait_for(provider["config_url"], 120)
        process = subprocess.Popen([sys.executable, str(ROOT / "mcp" / "mcp_server.py")], stdout=log, stderr=log, env={
            **os.environ, "HEALTH_API_URL": health_api, "HEALTH_API_KEY": "", "FASTMCP_HOME": str(folder / "home"),
            "MCP_TRANSPORT": "http", "MCP_PORT": str(mcp_port), "MCP_PUBLIC_URL": public_url,
            "MCP_OIDC_CONFIG_URL": provider["config_url"], "MCP_OIDC_CLIENT_ID": "stat-check",
            "MCP_OIDC_CLIENT_SECRET": "test-only-secret",
            "MCP_OIDC_ALLOWED_USERS": "allowed@example.com, unverified@example.com",
        })
        wait_for(f"{public_url}/mcp", 60)
        yield public_url
    finally:
        if process:
            process.terminate()
            process.wait(10)
        subprocess.run(["docker", "stop", "-t", "1", container], capture_output=True)
        log.seek(0)
        print(log.read()[-4000:])
        log.close()


def new_browser():
    """Browsers send "Secure" cookies to http://localhost; Python doesn't
    unless told to."""
    jar = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))
    return httpx2.Client(timeout=30, cookies=jar)


def submit_form(page, browser, user):
    """Fill in and send the page's form, as a person would."""
    form = re.search(r"<form\b([^>]*)>(.*?)</form>", page.text, re.S | re.I)
    assert form, f"{page.status_code} {page.url}\n{page.text[:1500]}"
    attribute = lambda tag, name: html.unescape(m[1]) if (m := re.search(rf'\b{name}="([^"]*)"', tag)) else None  # noqa: E731
    fields = {}
    for tag in re.findall(r"<(?:input|button)\b[^>]*>", form[2], re.I):
        name, kind = attribute(tag, "name"), (attribute(tag, "type") or "").lower()
        if not name or name in fields or kind == "checkbox":
            continue
        fields[name] = PASSWORD if kind == "password" else attribute(tag, "value") or ""
        if name in ("login", "username"):
            fields[name] = f"{user}@example.com"
    return browser.post(urljoin(str(page.url), attribute(form[1], "action") or str(page.url)), data=fields)


def sign_in(server, user, scope=None):
    """The whole flow. `scope` is what the client asks for. Returns the client ID and the token response."""
    with new_browser() as browser:
        client_id = browser.post(f"{server}/register", json={
            "redirect_uris": [CLIENT_REDIRECT], "client_name": "test", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}).json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        page = browser.get(f"{server}/authorize", params={
            "client_id": client_id, "redirect_uri": CLIENT_REDIRECT, "response_type": "code", "state": "s",
            "code_challenge": challenge, "code_challenge_method": "S256", **({"scope": scope} if scope else {})})
        for _ in range(20):
            if page.is_redirect:
                target = urljoin(str(page.url), page.headers["location"])
                if target.startswith(CLIENT_REDIRECT):
                    break
                page = browser.get(target)
            else:
                page = submit_form(page, browser, user)
        else:
            pytest.fail(f"never came back to the client: {page.url}\n{page.text[:1500]}")
        answer = parse_qs(urlsplit(target).query)
        assert "code" in answer, answer
        token = browser.post(f"{server}/token", data={
            "grant_type": "authorization_code", "code": answer["code"][0], "redirect_uri": CLIENT_REDIRECT,
            "client_id": client_id, "code_verifier": verifier})
        assert token.status_code == 200, token.text
        return client_id, token.json()


def call_readiness(server, access_token):
    """HTTP status and body of one tool call, session set-up included."""
    headers = {"accept": "application/json, text/event-stream"}
    if access_token:
        headers["authorization"] = f"Bearer {access_token}"
    with httpx2.Client(timeout=30, headers=headers) as client:
        start = client.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        if start.status_code != 200:
            return start.status_code, start.text
        if session := start.headers.get("mcp-session-id"):
            client.headers["mcp-session-id"] = session
        client.post(f"{server}/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        call = client.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                  "params": {"name": "readiness", "arguments": {}}})
        return call.status_code, call.text


@pytest.mark.parametrize("scope", [None, "openid", "openid profile email offline_access"])
def test_listed_user_gets_in_and_stays_in(server, scope):
    client_id, token = sign_in(server, "allowed", scope)
    status, body = call_readiness(server, token["access_token"])
    assert status == 200 and "typical" in body

    assert token.get("refresh_token"), "no refresh token: the client would have to sign in again every hour"
    again = httpx2.post(f"{server}/token", data={
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"], "client_id": client_id}, timeout=30)
    assert again.status_code == 200, again.text
    status, body = call_readiness(server, again.json()["access_token"])
    assert status == 200 and "typical" in body


def test_user_not_on_the_list_is_refused(server):
    _, token = sign_in(server, "stranger")
    assert call_readiness(server, token["access_token"])[0] == 401


def test_unverified_email_is_refused(server, request):
    """The address is on the list, but the provider doesn't vouch for it."""
    if "dex" in request.node.name:
        pytest.skip("Dex marks every static user's email verified")
    _, token = sign_in(server, "unverified")
    assert call_readiness(server, token["access_token"])[0] == 401


@pytest.mark.parametrize("token", [None, "made-up"])
def test_no_or_bad_token_is_refused(server, token):
    assert call_readiness(server, token)[0] == 401
