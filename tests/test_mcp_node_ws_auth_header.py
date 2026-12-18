"""Regression tests: MCP node WebSocket accepts Authorization Bearer header.

Native clients must not put session tokens in URLs. The header token is
preferred; the legacy query token remains a fallback for older clients.
Identity and tier always come from server-side token resolution, never from
client-supplied user_id/tier query claims.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from app.routes import mcp_node

VALID = "valid" + "-token"
INVALID = "invalid" + "-token"


def _socket(headers=None, query_params=None):
    return SimpleNamespace(
        accept=AsyncMock(),
        send_json=AsyncMock(),
        close=AsyncMock(),
        headers=headers or {},
        query_params=query_params or {},
        receive_json=AsyncMock(side_effect=WebSocketDisconnect()),
    )


@pytest.fixture
def node_auth(monkeypatch):
    registry = {}
    monkeypatch.setattr(mcp_node, "CONNECTED_CLIENTS", registry)

    def decode(token):
        if token != VALID:
            raise ValueError("bad token")
        return {"sub": "owner", "client_id": "own"}

    monkeypatch.setattr(mcp_node, "decode_jwt_token", decode)
    monkeypatch.setattr(
        mcp_node.tier_service, "get_user_tier", lambda user: mcp_node.UserTier.REGISTERED
    )
    return registry


def _connected_params(ws):
    for call in ws.send_json.await_args_list:
        if call.args and call.args[0].get("method") == "connected":
            return call.args[0]["params"]
    return None


def test_bearer_header_parsing():
    parse = mcp_node._bearer_token_from_headers
    assert parse({"authorization": "Bearer " + VALID}) == VALID
    assert parse({"authorization": "bearer  " + VALID + " "}) == VALID
    assert parse({"authorization": "Basic abc"}) == ""
    assert parse({"authorization": "Bearer"}) == ""
    assert parse({}) == ""
    assert parse(None) == ""


@pytest.mark.asyncio
async def test_header_token_connects_without_query_token(node_auth):
    ws = _socket(headers={"authorization": "Bearer " + VALID})
    await mcp_node.websocket_connect(ws)
    params = _connected_params(ws)
    assert params is not None
    assert params["user_id"] == "owner"
    assert params["tier"] == "registered"


@pytest.mark.asyncio
async def test_header_token_preferred_over_query_token(node_auth):
    # A stale/invalid query token must not shadow a valid header token.
    ws = _socket(headers={"authorization": "Bearer " + VALID})
    await mcp_node.websocket_connect(ws, token=INVALID)
    assert _connected_params(ws) is not None


@pytest.mark.asyncio
async def test_query_token_legacy_fallback_still_works(node_auth):
    ws = _socket()
    await mcp_node.websocket_connect(ws, token=VALID)
    assert _connected_params(ws) is not None


@pytest.mark.asyncio
async def test_invalid_header_token_rejected(node_auth):
    ws = _socket(headers={"authorization": "Bearer " + INVALID})
    await mcp_node.websocket_connect(ws)
    assert _connected_params(ws) is None
    ws.close.assert_awaited()
    assert ws.close.await_args.kwargs.get("code") == 4001


@pytest.mark.asyncio
async def test_client_tier_and_user_claims_ignored(node_auth):
    ws = _socket(headers={"authorization": "Bearer " + VALID})
    await mcp_node.websocket_connect(
        ws, user_id="someone-else", tier="enterprise"
    )
    params = _connected_params(ws)
    assert params is not None
    assert params["user_id"] == "owner"
    assert params["tier"] == "registered"
