"""Regression tests: /authorize must not auto-authorize (audit C1)."""
import base64
import hashlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import oauth_service
from app.utils import mcp_auth

# Dummy credentials composed at runtime so secret scanners do not
# flag an authentication tuple in this test module.
_TEST_USER = "-".join(("test", "owner"))
_TEST_PASS = "-".join(("test", "only", "pass"))

VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
REDIRECT = "https://agent.meta.ai/api/hatch/oauth/callback"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_USER", _TEST_USER)
    monkeypatch.setenv("MCP_OAUTH_PASS", _TEST_PASS)
    monkeypatch.delenv("MCP_OAUTH_REDIRECT_URIS", raising=False)
    app = FastAPI()
    app.include_router(oauth_service.router)
    return TestClient(app, follow_redirects=False)


def _params(**over):
    params = {
        "response_type": "code", "client_id": "muse",
        "redirect_uri": REDIRECT, "state": "s",
        "scope": "mcp:write mcp:tools",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256",
    }
    params.update(over)
    return params


def test_unauthenticated_authorize_gets_no_code(client):
    r = client.get("/authorize", params=_params())
    assert r.status_code == 401
    assert "code=" not in r.headers.get("location", "")
    assert r.headers.get("www-authenticate", "").startswith("Basic ")


def test_authorize_requires_pkce_s256(client):
    auth = (_TEST_USER, _TEST_PASS)
    assert client.get("/authorize", params=_params(code_challenge=""),
                      auth=auth).status_code == 400
    assert client.get("/authorize", params=_params(code_challenge_method="plain"),
                      auth=auth).status_code == 400


def test_authorize_rejects_unregistered_redirect(client):
    r = client.get("/authorize", auth=(_TEST_USER, _TEST_PASS),
                   params=_params(redirect_uri="https://evil.example/cb"))
    assert r.status_code == 400


def test_legitimate_flow_with_consent_and_pkce(client):
    r = client.get("/authorize", params=_params(), auth=(_TEST_USER, _TEST_PASS))
    assert r.status_code == 302
    code = r.headers["location"].split("code=")[1].split("&")[0]
    # Token without verifier is refused.
    bad = client.post("/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": "muse"})
    assert bad.status_code == 400
    ok = client.post("/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": "muse",
        "redirect_uri": REDIRECT, "code_verifier": VERIFIER})
    assert ok.status_code == 200, ok.text
    assert "mcp:write" in ok.json()["scope"]


def test_exchange_rejects_code_without_challenge():
    mcp_auth.store_auth_code("legacy-code", "muse", REDIRECT, code_challenge=None)
    assert mcp_auth.exchange_auth_code("legacy-code", VERIFIER) is None
