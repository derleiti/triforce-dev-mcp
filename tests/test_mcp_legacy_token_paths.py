"""Legacy MCP credential paths are removed (MCP spec 2026-07-28).

Access tokens travel in the Authorization Bearer header only: a credential
in the query string or in an X-MCP-Token header is rejected outright, even
if the token itself would be valid and even if the old
ALLOW_QUERY_TOKEN_AUTH switch is set. It must never silently downgrade to
public_guest. The node WebSocket query fallback (app/routes/mcp_node.py)
is a separate transport and is not covered here.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.utils import auth_middleware, mcp_auth


def _request(path="/v1/mcp", query=b"", headers=None, client="203.0.113.10"):
    return Request({
        "type": "http", "method": "POST", "path": path,
        "headers": headers or [], "query_string": query,
        "client": (client, 12345), "server": ("api.ailinux.me", 443),
        "scheme": "https", "state": {},
    })


@pytest.fixture(autouse=True)
def _no_local_bypass(monkeypatch):
    monkeypatch.setattr(mcp_auth, "MCP_ALLOW_UNAUTHENTICATED_LOCAL", False)
    # Even a token the store would accept must not authenticate via legacy paths.
    monkeypatch.setattr(mcp_auth, "is_valid_token", lambda token: token == "valid-token")
    monkeypatch.setattr(mcp_auth, "get_token_metadata", lambda token: {"user": "svc"})
    monkeypatch.setattr(auth_middleware, "is_valid_token", lambda token: token == "valid-token")


def _require(request):
    return asyncio.run(mcp_auth.require_mcp_auth(request))


@pytest.mark.parametrize("param", ["access_token", "mcp_token", "token"])
def test_query_credential_rejected_even_when_valid_and_env_set(monkeypatch, param):
    monkeypatch.setenv("ALLOW_QUERY_TOKEN_AUTH", "1")
    req = _request(query=f"{param}=valid-token".encode())
    with pytest.raises(HTTPException) as exc:
        _require(req)
    assert exc.value.status_code == 401
    assert "resource_metadata=" in exc.value.headers["WWW-Authenticate"]
    assert "authorization_server" not in exc.value.headers["WWW-Authenticate"]


def test_x_mcp_token_header_rejected_even_when_valid():
    req = _request(headers=[(b"x-mcp-token", b"valid-token")])
    with pytest.raises(HTTPException) as exc:
        _require(req)
    assert exc.value.status_code == 401


def test_invalid_bearer_is_not_downgraded_to_guest():
    req = _request(headers=[(b"authorization", b"Bearer wrong-token")])
    with pytest.raises(HTTPException) as exc:
        _require(req)
    assert exc.value.status_code == 401
    assert "resource_metadata=" in exc.value.headers["WWW-Authenticate"]


def test_valid_bearer_still_authenticates():
    req = _request(headers=[(b"authorization", b"Bearer valid-token")])
    assert _require(req) == "oauth_client"
    assert req.state.mcp_auth_method == "bearer"


def test_no_credentials_still_public_guest():
    assert _require(_request()) == "public_guest"


def test_session_id_query_param_is_not_a_credential():
    # SSE messages posts carry session_id in the query; that stays legal.
    req = _request(path="/v1/mcp/messages", query=b"session_id=abc123")
    assert _require(req) == "public_guest"


# --- AuthMiddleware layer -------------------------------------------------

def _dispatch(request):
    middleware = auth_middleware.AuthMiddleware(app=lambda scope, receive, send: None)

    async def call_next(req):
        return JSONResponse({"ok": True}, status_code=200)

    return asyncio.run(middleware.dispatch(request, call_next))


def _external(path, query=b"", headers=None):
    return _request(
        path=path, query=query,
        headers=[(b"x-forwarded-port", b"9100")] + (headers or []),
    )


def test_middleware_rejects_query_credential_on_mcp_path(monkeypatch):
    monkeypatch.setenv("ALLOW_QUERY_TOKEN_AUTH", "1")
    resp = _dispatch(_external("/v1/mcp/sse", query=b"access_token=valid-token"))
    assert resp.status_code == 401
    assert "resource_metadata=" in resp.headers["WWW-Authenticate"]
    assert "authorization_server" not in resp.headers["WWW-Authenticate"]


def test_middleware_rejects_x_mcp_token_on_mcp_path():
    resp = _dispatch(_external("/v1/mcp/sse", headers=[(b"x-mcp-token", b"valid-token")]))
    assert resp.status_code == 401


def test_middleware_valid_bearer_passes_and_invalid_bearer_401():
    ok = _dispatch(_external("/v1/mcp/sse", headers=[(b"authorization", b"Bearer valid-token")]))
    assert ok.status_code == 200
    bad = _dispatch(_external("/v1/mcp/sse", headers=[(b"authorization", b"Bearer wrong-token")]))
    assert bad.status_code == 401
    assert "resource_metadata=" in bad.headers["WWW-Authenticate"]


def test_middleware_non_mcp_401_has_no_authorization_server_param():
    resp = _dispatch(_external("/v1/some-protected-thing"))
    assert resp.status_code == 401
    assert "authorization_server" not in resp.headers["WWW-Authenticate"]
