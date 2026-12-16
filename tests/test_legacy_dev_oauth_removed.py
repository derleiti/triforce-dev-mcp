"""Legacy Dev MCP OAuth (old scopes/token issuance) must stay removed.

Dev access is only via the owner login (dev_oauth, scope "mcp",
resource /v1/mcp/triforce). Persistent service/workspace tokens may
still authenticate, but never grant full Dev access.
"""
import pytest
from starlette.requests import Request

from app.routes.oauth_service import oauth_metadata
from app.utils import mcp_auth


def _request(path, headers=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": raw, "client": ("203.0.113.10", 12345),
        "server": ("api.ailinux.me", 443), "state": {},
    })


def test_legacy_oauth_issuance_removed():
    for name in ("create_token", "store_auth_code", "exchange_auth_code",
                 "filter_scopes", "get_token_scope", "SUPPORTED_MCP_SCOPES",
                 "MCP_AUTH_USER", "MCP_AUTH_PASS"):
        assert not hasattr(mcp_auth, name), name


@pytest.mark.asyncio
async def test_legacy_scoped_token_never_full_access(monkeypatch):
    monkeypatch.setattr(mcp_auth, "is_valid_token", lambda t: t == "legacy-token")
    monkeypatch.setattr(mcp_auth, "get_token_metadata", lambda t: {
        "user": "zombie", "scope": "mcp mcp:write mcp:tools",
    })
    request = _request("/v1/private-admin", {"Authorization": "Bearer legacy-token"})
    assert await mcp_auth.require_mcp_auth(request) == "oauth_client"
    assert request.state.mcp_auth_full_access is False


@pytest.mark.asyncio
async def test_owner_discovery_scopes_only_mcp():
    for path in ("/.well-known/oauth-authorization-server",
                 "/.well-known/oauth-authorization-server/triforce-oauth"):
        meta = await oauth_metadata(_request(path))
        assert meta["scopes_supported"] == ["mcp"]
