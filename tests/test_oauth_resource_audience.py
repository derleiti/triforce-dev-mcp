"""RFC 8707 step B: audience stored/enforced, resource parameter mandatory.

Step A logged clients that omitted resource; step B rejects them in both
the authorize and token requests. Legacy grants without aud stay valid.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import oauth_service as routes
from app.services import dev_oauth as auth

URI = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "x" * 64
IDENTITY = {"provider": "google", "email": auth.OWNER}


@pytest.fixture(autouse=True)
def oauth_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DIRECTORY", tmp_path / "oauth")


def seed(kind, data, ttl=600, family="fam"):
    with auth.transaction() as db:
        return auth.save(db, kind, data, ttl, family)


def grants():
    with auth.transaction() as db:
        rows = db.execute("SELECT kind, data FROM grants").fetchall()
    return [(kind, json.loads(data)) for kind, data in rows]


def code_form(code, **overrides):
    form = dict(
        grant_type="authorization_code",
        code=code,
        client_id="tf-test",
        redirect_uri=URI,
        code_verifier=VERIFIER,
    )
    form.update(overrides)
    return form


def seed_code(**overrides):
    data = dict(
        client_id="tf-test",
        redirect_uri=URI,
        challenge=auth.pkce(VERIFIER),
        identity=IDENTITY,
        aud=auth.RESOURCE,
    )
    data.update(overrides)
    return seed("code", data, ttl=60)


class Headers(dict):
    def getlist(self, name):
        value = self.get(name)
        return [value] if value else []


def request_for(token):
    return SimpleNamespace(
        headers=Headers(authorization=f"Bearer {token}"),
        state=SimpleNamespace(),
    )


def test_exchange_missing_resource_rejected_and_code_survives(caplog):
    code = seed_code()
    with caplog.at_level(logging.WARNING, logger="ailinux.oauth"):
        assert auth._exchange(code_form(code)) is None
    assert "oauth_resource_rejected endpoint=token client_id=tf-test" in caplog.text
    assert code not in caplog.text
    # The code was not consumed: retrying with resource completes the grant
    # and the issued grants carry the audience.
    result = auth._exchange(code_form(code, resource=auth.RESOURCE))
    assert result and result["access_token"] and result["refresh_token"]
    stored = {kind: data for kind, data in grants()}
    assert stored["access"]["aud"] == auth.RESOURCE
    assert stored["refresh"]["aud"] == auth.RESOURCE


def test_exchange_with_resource_does_not_log_rejection(caplog):
    code = seed_code()
    with caplog.at_level(logging.INFO, logger="ailinux.oauth"):
        result = auth._exchange(code_form(code, resource=auth.RESOURCE))
    assert result
    assert "oauth_resource_rejected" not in caplog.text


def test_exchange_rejects_wrong_resource():
    code = seed_code()
    assert auth._exchange(code_form(code, resource="https://evil.example/mcp")) is None


def test_exchange_rejects_foreign_audience_grant():
    code = seed_code(aud="https://evil.example/mcp")
    assert auth._exchange(code_form(code, resource=auth.RESOURCE)) is None


def test_refresh_missing_resource_rejected_and_token_survives(caplog):
    first = auth._exchange(code_form(seed_code(), resource=auth.RESOURCE))
    refresh = dict(
        grant_type="refresh_token",
        refresh_token=first["refresh_token"],
        client_id="tf-test",
    )
    with caplog.at_level(logging.WARNING, logger="ailinux.oauth"):
        assert auth._exchange(refresh) is None
    assert "oauth_resource_rejected endpoint=token" in caplog.text
    assert first["refresh_token"] not in caplog.text
    # Not marked spent: retrying with resource rotates and keeps audience.
    second = auth._exchange({**refresh, "resource": auth.RESOURCE})
    assert second and second["access_token"] != first["access_token"]
    stored = {kind: data for kind, data in grants() if kind in ("access", "refresh")}
    assert stored["access"]["aud"] == auth.RESOURCE
    assert stored["refresh"]["aud"] == auth.RESOURCE


def test_legacy_refresh_without_aud_gains_audience_with_resource():
    # Pre-audience refresh grant: accepted once, upgraded on rotation.
    token = seed(
        "refresh",
        {"client_id": "tf-test", "identity": IDENTITY},
    )
    result = auth._exchange(
        dict(
            grant_type="refresh_token",
            refresh_token=token,
            client_id="tf-test",
            resource=auth.RESOURCE,
        )
    )
    assert result
    stored = {kind: data for kind, data in grants() if kind in ("access", "refresh")}
    assert stored["access"]["aud"] == auth.RESOURCE
    assert stored["refresh"]["aud"] == auth.RESOURCE


def test_authenticate_accepts_own_audience():
    token = seed(
        "access",
        {"client_id": "tf-test", "identity": IDENTITY, "aud": auth.RESOURCE},
    )
    request = request_for(token)
    assert asyncio.run(auth.authenticate(request)) == auth.OWNER
    assert request.state.mcp_auth_client_id == "tf-test"


def test_authenticate_rejects_foreign_audience():
    token = seed(
        "access",
        {
            "client_id": "tf-test",
            "identity": IDENTITY,
            "aud": "https://evil.example/mcp",
        },
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth.authenticate(request_for(token)))
    assert exc.value.status_code == 401
    assert "resource_metadata" in exc.value.headers["WWW-Authenticate"]


def test_authenticate_accepts_legacy_grant_without_audience():
    # Grants issued before audience binding must not be mass-invalidated.
    token = seed("access", {"client_id": "tf-test", "identity": IDENTITY})
    assert asyncio.run(auth.authenticate(request_for(token))) == auth.OWNER


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("MCP_OAUTH_REDIRECT_URIS", raising=False)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app, base_url="https://api.ailinux.me", follow_redirects=False)


def authorize_params(client, **overrides):
    cid = client.post("/register", json={"redirect_uris": [URI]}).json()["client_id"]
    params = dict(
        response_type="code",
        client_id=cid,
        state="opaque",
        redirect_uri=URI,
        code_challenge_method="S256",
        code_challenge=auth.pkce(VERIFIER),
    )
    params.update(overrides)
    return params


def test_authorize_missing_resource_rejected_and_logged(client, caplog):
    params = authorize_params(client)
    with caplog.at_level(logging.WARNING, logger="ailinux.oauth"):
        response = client.get("/authorize", params=params)
    assert response.status_code == 400
    assert "location" not in response.headers
    assert (
        f"oauth_resource_rejected endpoint=authorize client_id={params['client_id']}"
        in caplog.text
    )
    assert [data for kind, data in grants() if kind == "pending"] == []


def test_authorize_with_resource_accepted_and_aud_stored(client):
    params = authorize_params(client, resource=auth.RESOURCE)
    response = client.get("/authorize", params=params)
    assert response.status_code == 200
    pending = [data for kind, data in grants() if kind == "pending"]
    assert pending and pending[0]["aud"] == auth.RESOURCE


def test_authorize_wrong_resource_rejected(client):
    params = authorize_params(client, resource="https://evil.example/mcp")
    assert client.get("/authorize", params=params).status_code == 400


def test_authorize_duplicate_resource_rules_unchanged(client):
    params = authorize_params(client)
    identical = urlencode(params) + f"&resource={auth.RESOURCE}&resource={auth.RESOURCE}"
    assert client.get(f"/authorize?{identical}").status_code == 200
    differing = urlencode(params) + f"&resource={auth.RESOURCE}&resource=https://evil.example/mcp"
    assert client.get(f"/authorize?{differing}").status_code == 400
