"""Dev authorization through the real routes and middleware, with offline providers."""

import asyncio
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit, urlencode

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import mcp, oauth_service as routes
from app.services import dev_oauth as auth
from app.utils.auth_middleware import AuthMiddleware

URI = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "x" * 64
ORIGIN = {"origin": "https://api.ailinux.me"}
RPC = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DIRECTORY", tmp_path / "oauth")
    monkeypatch.setattr(routes, "ACCOUNTS", tmp_path / "users.json")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google")
    monkeypatch.delenv("TRIFORCE_GOOGLE_SUB", raising=False)
    monkeypatch.delenv("MCP_OAUTH_REDIRECT_URIS", raising=False)
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(mcp.public_router, prefix="/v1")
    app.include_router(mcp.router, prefix="/v1")
    app.include_router(routes.router)
    return TestClient(
        app,
        base_url="https://api.ailinux.me",
        follow_redirects=False,
        headers={"X-Forwarded-Port": "9100"},
    )


def params(client):
    cid = client.post("/register", json={"redirect_uris": [URI]}).json()["client_id"]
    return dict(
        response_type="code",
        client_id=cid,
        state="opaque&state",
        redirect_uri=URI,
        code_challenge_method="S256",
        code_challenge=auth.pkce(VERIFIER),
        resource=auth.RESOURCE,
    )


def begin(client):
    q = params(client)
    response = client.get("/authorize", params=q)
    assert response.status_code == 200 and "code=" not in response.headers.get(
        "location", ""
    )
    assert "accounts.google.com/gsi" not in response.text
    assert "Mit Google über AILinuX anmelden" in response.text
    return q, re.search(r'admin-post\.php\?action=triforce_owner&(?:amp;)?state=([^"]+)', response.text)[1]


def finish(client, q, response, choice="allow"):
    assert response.status_code == 200
    csrf = re.search('name="csrf" value="([^"]+)"', response.text)[1]
    form = dict(csrf=csrf, choice=choice)
    reply = client.post("/consent", headers=ORIGIN, data=form)
    assert reply.status_code == 303
    assert client.post("/consent", headers=ORIGIN, data=form).status_code == 403
    result = parse_qs(urlsplit(reply.headers["location"]).query)
    assert result["state"] == [q["state"]]
    assert result["iss"] == [auth.ISSUER]
    if choice == "deny":
        assert "code" not in result and result["error"] == ["access_denied"]
        return
    return dict(
        grant_type="authorization_code",
        code=result["code"][0],
        client_id=q["client_id"],
        redirect_uri=URI,
        code_verifier=VERIFIER,
    )


def google(client, monkeypatch, **overrides):
    q, nonce = begin(client)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        routes.GOOGLE,
        "get_signing_key_from_jwt",
        lambda _: SimpleNamespace(key=key.public_key()),
    )
    now = int(time.time())
    claims = dict(
        iss="https://accounts.google.com",
        aud="test-google",
        email=auth.OWNER,
        sub="123",
        hd="ailinux.me",
        email_verified=True,
        nonce=nonce,
        iat=now,
        exp=now + 120,
    )
    cred = jwt.encode({**claims, **overrides}, key, algorithm="RS256")
    return q, client.post(
        "/authorize/google", headers=ORIGIN, data={"credential": cred}
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"email": "other@ailinux.me"},
        {"email_verified": False},
        {"aud": "wrong"},
        {"nonce": "bad"},
        {"hd": None},
        {"exp": 1},
    ],
)
def test_bad_google(client, monkeypatch, bad):
    assert google(client, monkeypatch, **bad)[1].status_code == 403


def test_cancel(client, monkeypatch):
    finish(client, *google(client, monkeypatch), choice="deny")


def test_full_flow(client, monkeypatch):
    form = finish(client, *google(client, monkeypatch))
    for change in (
        {"client_id": "other"},
        {"redirect_uri": "https://example.org"},
        {"resource": auth.ISSUER},
        {"code_verifier": "bad"},
    ):
        assert client.post("/token", data={**form, **change}).status_code == 400
    tokens = client.post("/token", data=form).json()
    assert client.post("/token", data=form).status_code == 400
    headers = {"authorization": "Bearer " + tokens["access_token"]}
    init = client.post(auth.PATH, headers=headers, json={**RPC, "method": "initialize"})
    assert "result" in init.json() and "mcp-session-id" not in init.headers
    listing = client.post(auth.PATH, headers=headers, json=RPC)
    assert "shell" in {r["name"] for r in listing.json()["result"]["tools"]}
    assert client.post("/v1/mcp", headers=headers, json=RPC).status_code == 401
    refresh = dict(
        grant_type="refresh_token",
        client_id=form["client_id"],
        refresh_token=tokens["refresh_token"],
        resource=auth.RESOURCE,
    )
    rotated = client.post("/token", data=refresh).json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    # Entry 341: reuse within the 90s grace window succeeds (logged/alerted)
    # instead of revoking the family; family stays alive.
    assert client.post("/token", data=refresh).status_code == 200
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 200
    assert (
        client.post(
            "/token", data={**refresh, "refresh_token": rotated["refresh_token"]}
        ).status_code
        == 200
    )


def test_wordpress_admin_and_removal(client, monkeypatch):
    q, state = begin(client)
    active = True

    async def wp(action, payload):
        if not active:
            raise HTTPException(403, "revoked")
        if action == "exchange":
            return dict(uid=17, email="second@example.org", ticket="check", state=state)
        assert action == "check" and payload == {"ticket": "check"}
        return dict(uid=17)

    monkeypatch.setattr(auth, "wordpress", wp)
    response = client.post(
        "/authorize/wordpress",
        headers={"origin": "https://ailinux.me"},
        data={"proof": "sample"},
    )
    assert "second@example.org" in response.text
    form = finish(client, q, response)
    tokens = client.post("/token", data=form).json()
    headers = {"authorization": "Bearer " + tokens["access_token"]}
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 200
    active = False
    # Entry 341: positive-only 30s check_admin cache; revocation propagates
    # within ADMIN_CACHE_TTL. Expire the cache to assert the bound.
    for key in list(auth._admin_cache):
        auth._admin_cache[key] = 0
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 403
    assert (
        client.post(
            "/token",
            data=dict(
                grant_type="refresh_token",
                client_id=q["client_id"],
                refresh_token=tokens["refresh_token"],
                resource=auth.RESOURCE,
            ),
        ).status_code
        == 403
    )


def test_discovery_and_legacy_denied(client):
    assert (
        "mailto:admin@ailinux.me"
        in client.get(auth.PATH, headers={"accept": "text/html"}).text
    )
    response = client.post(auth.PATH, json=RPC)
    assert response.status_code == 401
    metadata = re.search(
        'resource_metadata="([^"]+)"', response.headers["www-authenticate"]
    )[1]
    assert client.get(metadata).json()["resource"] == auth.RESOURCE
    for grant in ("password", "client_credentials"):
        assert client.post("/token", data={"grant_type": grant}).status_code == 400
    for header in ("Basic abc", "Bearer expired"):
        assert (
            client.post(
                auth.PATH, headers={"Authorization": header}, json=RPC
            ).status_code
            == 401
        )
    q = params(client)
    for change in (
        {"redirect_uri": "https://example.org"},
        {"code_challenge_method": "plain"},
        {"client_id": "wrong"},
        {"scope": "admin"},
    ):
        assert client.get("/authorize", params={**q, **change}).status_code == 400
    assert (
        client.post(
            "/authorize/wordpress", headers=ORIGIN, data={"proof": "x"}
        ).status_code
        == 403
    )


def test_bound_google_and_revoke(client, monkeypatch):
    routes.ACCOUNTS.write_text('{"admin@ailinux.me":{"google_sub":"123"}}')
    assert google(client, monkeypatch, sub="different")[1].status_code == 403
    form = finish(client, *google(client, monkeypatch, hd=None))
    tokens = client.post("/token", data=form).json()
    assert (
        client.post("/revoke", data={"token": tokens["refresh_token"]}).status_code
        == 200
    )
    headers = {"authorization": "Bearer " + tokens["access_token"]}
    assert client.post(auth.PATH, headers=headers, json=RPC).status_code == 401


def test_expired_code(client, monkeypatch):
    form = finish(client, *google(client, monkeypatch))
    with auth.transaction() as db:
        db.execute("UPDATE grants SET expires=0 WHERE kind='code'")
    assert client.post("/token", data=form).status_code == 400


def test_wrong_state_wordpress(client, monkeypatch):
    begin(client)

    async def wp(action, payload):
        return dict(uid=1, email="other@example.org", ticket="check", state="different")

    monkeypatch.setattr(auth, "wordpress", wp)
    response = client.post(
        "/authorize/wordpress",
        headers={"origin": "https://ailinux.me"},
        data={"proof": "sample"},
    )
    assert response.status_code == 403


def test_retired_urls_never_challenge_for_basic(client):
    for path in ("/v1/mcp/service", "/mcp/claude", "/auth/auto", "/auth/create-token"):
        response = client.post(path, json=RPC)
        assert response.status_code == 410
        assert "www-authenticate" not in response.headers


def test_wordpress_provider_key_dashboard(monkeypatch):
    import hashlib
    from unittest.mock import AsyncMock
    from app.routes import tristar_settings as settings

    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(settings.router, prefix="/v1")
    dashboard = TestClient(
        app, base_url="https://api.ailinux.me", headers={"X-Forwarded-Port": "9100"}
    )
    path = "/v1/tristar/settings/wordpress-keys"
    proof = "a" * 64
    headers = {"X-TriForce-Vault-Proof": proof, "Content-Type": "application/json"}
    check = AsyncMock(return_value={"uid": 7})
    monkeypatch.setattr(auth, "wordpress", check)
    read = AsyncMock(return_value={"gemini_api_key": "example", "redis_url": "private"})
    write = AsyncMock()
    monkeypatch.setattr(settings.settings_controller, "get_api_keys", read)
    monkeypatch.setattr(settings.settings_controller, "set_api_keys", write)
    assert dashboard.get(path).status_code == 403
    check.assert_not_awaited()
    assert dashboard.get(path, headers=headers).json() == {
        "api_keys": {"gemini_api_key": "****"}
    }
    check.assert_awaited_with(
        "vault-check", {"proof": proof, "binding": hashlib.sha256(b"GET\n").hexdigest()}
    )
    for key, value in (("redis_url", "blocked"), ("gemini_api_key", "abc\ninvalid")):
        assert (
            dashboard.put(
                path, headers=headers, json={"keys": {key: value}}
            ).status_code
            == 400
        )
    write.assert_not_awaited()
    raw = b'{"keys":{"gemini_api_key":"example"}}'
    result = dashboard.put(path, headers=headers, content=raw)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert "private" not in result.text and "example" not in result.text
    check.assert_awaited_with(
        "vault-check",
        {"proof": proof, "binding": hashlib.sha256(b"PUT\n" + raw).hexdigest()},
    )
    write.assert_awaited_once_with(
        {"gemini_api_key": "example"}, modified_by="wordpress:7"
    )
    check.side_effect = HTTPException(403, "revoked")
    assert dashboard.get(path, headers=headers).status_code == 403
    assert (
        dashboard.get("/v1/tristar/settings/api-keys", headers=headers).status_code
        == 401
    )


def test_wordpress_uid_string_from_transient(monkeypatch):
    """Redis-backed WP transients return scalar uid ints as JSON strings."""

    def fake_client(uid):
        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"uid": uid}

        class Client:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, json):
                return Response()

        return Client

    monkeypatch.setattr(auth.httpx, "AsyncClient", fake_client("17"))
    assert asyncio.run(auth.wordpress("check", {"ticket": "x"})) == {"uid": 17}
    for bad in ("0", "017", " 17", True, 17.0, None):
        monkeypatch.setattr(auth.httpx, "AsyncClient", fake_client(bad))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(auth.wordpress("check", {"ticket": "x"}))
        assert exc.value.status_code == 503


def test_identical_resource_duplicate_accepted(client):
    q = params(client)
    # Identical resource appears twice (Muse embeds it + client appends it)
    pairs = list(q.items()) + [("resource", auth.RESOURCE)]
    url = "/authorize?" + urlencode(pairs)
    response = client.get(url)
    assert response.status_code == 200
    assert "Anmelden" in response.text


def test_identical_scope_duplicate_accepted(client):
    q = params(client)
    q["scope"] = "mcp"
    pairs = list(q.items()) + [("scope", "mcp")]
    url = "/authorize?" + urlencode(pairs)
    response = client.get(url)
    assert response.status_code == 200


def test_differing_resource_duplicate_rejected(client):
    q = params(client)
    pairs = list(q.items()) + [("resource", "https://evil.example")]
    url = "/authorize?" + urlencode(pairs)
    response = client.get(url)
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid authorization request"


def test_differing_scope_duplicate_rejected(client):
    q = params(client)
    q["scope"] = "mcp"
    pairs = list(q.items()) + [("scope", "other")]
    url = "/authorize?" + urlencode(pairs)
    response = client.get(url)
    assert response.status_code == 400


def test_identical_state_duplicate_rejected(client):
    q = params(client)
    pairs = list(q.items()) + [("state", q["state"])]
    url = "/authorize?" + urlencode(pairs)
    response = client.get(url)
    assert response.status_code == 400


def test_existing_negatives_still_400(client):
    base = params(client)
    # redirect that fails allowed() (own domain)
    bad = dict(base)
    bad["redirect_uri"] = "https://api.ailinux.me/cb"
    bad["client_id"] = "tf-" + auth.digest(bad["redirect_uri"])
    assert client.get("/authorize", params=bad).status_code == 400
    # unknown client_id
    bad = dict(base)
    bad["client_id"] = "tf-unknown"
    assert client.get("/authorize", params=bad).status_code == 400
    # plain PKCE
    bad = dict(base)
    bad["code_challenge_method"] = "plain"
    assert client.get("/authorize", params=bad).status_code == 400
    # missing PKCE method
    bad = dict(base)
    del bad["code_challenge_method"]
    assert client.get("/authorize", params=bad).status_code == 400
    # bad scope
    bad = dict(base)
    bad["scope"] = "mcp offline_access"
    assert client.get("/authorize", params=bad).status_code == 400
    # wrong resource
    bad = dict(base)
    bad["resource"] = "https://other.example"
    assert client.get("/authorize", params=bad).status_code == 400
    # missing state
    bad = dict(base)
    del bad["state"]
    assert client.get("/authorize", params=bad).status_code == 400
