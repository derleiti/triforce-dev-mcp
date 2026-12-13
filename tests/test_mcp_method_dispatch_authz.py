"""S1 regression tests: JSON-RPC method dispatch must not bypass tool authz.

A tool name sent as the JSON-RPC ``method`` (legacy direct-method style,
e.g. ``{"method": "codebase_edit"}``) used to execute the MCP_HANDLERS
entry directly, skipping ``is_tool_allowed`` which only ran on the
``tools/call`` path.  Protocol methods stay protocol methods; legacy
direct-tool methods are routed through ``handle_tools_call`` so the exact
same authorization applies; anything else is ``-32601``.
"""
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.routes import mcp, mcp_remote
from app.utils import mcp_auth
from app.utils.triforce_logging import multi_logger


@pytest.fixture
def mcp_app(monkeypatch):
    monkeypatch.setattr(mcp, "_mcp_sessions", {})
    monkeypatch.setattr(mcp_auth, "MCP_ALLOW_UNAUTHENTICATED_LOCAL", False)
    monkeypatch.setattr(mcp_auth, "MCP_AUTH_USER", "test-user")
    monkeypatch.setattr(mcp_auth, "MCP_AUTH_PASS", "test-password")
    monkeypatch.setenv("MCP_OAUTH_USER", "test-user")
    monkeypatch.setenv("MCP_OAUTH_PASS", "test-password")
    monkeypatch.setattr(multi_logger, "log_mcp", AsyncMock())
    monkeypatch.setattr(multi_logger, "log_mcp_tool_call", AsyncMock())
    app = FastAPI()
    app.include_router(mcp.public_router, prefix="/v1")
    app.include_router(mcp.router, prefix="/v1")
    app.include_router(mcp_remote.router)
    return app


def transport(app):
    return ASGITransport(app=app, client=("203.0.113.20", 12345))


def owner_transport(app):
    # internal_full (owner/dev) profile: loopback source, as on the server
    # itself or through the authenticated dev MCP.  Plain basic auth from
    # an external address is authenticated but NOT full access.
    return ASGITransport(app=app, client=("127.0.0.1", 12345))


def rpc(method, params=None, req_id=1):
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}


def assert_tool_forbidden(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "MCP_TOOL_FORBIDDEN"


# ---------------------------------------------------------------------------
# Guest: tool names as JSON-RPC method must be authorized like tools/call
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method", [
    "codebase_edit",
    "codebase.edit",
    "codebase_create",
    "codebase_backup",
    "cli-agents_call",
    "cli-agents_start",
    "posts_create",
    "posts.create",
    "media_upload",
    "admin_crawler_control",
    "admin.crawler.config.set",
    "llm_invoke",
    "llm.invoke",
])
async def test_guest_direct_tool_method_is_forbidden(mcp_app, monkeypatch, method):
    handler = AsyncMock(return_value={"ok": True, "executed": method})
    # Replace every handler the legacy dispatch could reach, so a bypass
    # would be observable without touching files/agents/posts for real.
    for key in list(mcp.MCP_HANDLERS):
        monkeypatch.setitem(mcp.MCP_HANDLERS, key, handler)
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        reply = await client.post("/v1/mcp", json=rpc(method, {"path": "x", "title": "t"}))
    assert_tool_forbidden(reply)
    handler.assert_not_awaited()


async def test_guest_direct_tool_method_via_messages_endpoint(mcp_app, monkeypatch):
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setitem(mcp.MCP_HANDLERS, "codebase_edit", handler)
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        reply = await client.post(
            "/v1/mcp/messages", json=rpc("codebase_edit", {"path": "x"})
        )
    assert_tool_forbidden(reply)
    handler.assert_not_awaited()


async def test_guest_batch_direct_tool_method_is_forbidden(mcp_app, monkeypatch):
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setitem(mcp.MCP_HANDLERS, "codebase_edit", handler)
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        reply = await client.post("/v1/mcp", json=[
            rpc("codebase_edit", {"path": "x"}, req_id=1),
            rpc("ping", req_id=2),
        ])
    assert reply.status_code == 200, reply.text
    first, second = reply.json()
    assert first["result"]["isError"] is True
    assert first["result"]["structuredContent"]["code"] == "MCP_TOOL_FORBIDDEN"
    assert second["result"] == {}
    handler.assert_not_awaited()


@pytest.mark.parametrize("method", ["definitely_not_a_tool_xyz", "shell", "chat", "execute_mcp_tool", "logging/setLevel", "resources/templates/list"])
async def test_unknown_or_nonlegacy_method_is_method_not_found(mcp_app, method):
    """No new direct surface: names that were never MCP_HANDLERS keys (and
    unsupported protocol methods) stay -32601, even for tools like shell
    that exist only behind tools/call."""
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        reply = await client.post("/v1/mcp", json=rpc(method))
    assert reply.status_code == 200, reply.text
    assert reply.json()["error"]["code"] == -32601


async def test_guest_tools_call_privileged_still_forbidden(mcp_app):
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        reply = await client.post(
            "/v1/mcp", json=rpc("tools/call", {"name": "posts_create", "arguments": {"title": "t"}})
        )
        assert_tool_forbidden(reply)
        # shell is intercepted by the workspace bridge for unpaired guests
        # (MCP_SESSION_REQUIRED) -- either way it must not execute.
        shell = await client.post(
            "/v1/mcp", json=rpc("tools/call", {"name": "shell", "arguments": {"command": "id"}})
        )
        assert shell.json()["result"]["isError"] is True


# ---------------------------------------------------------------------------
# Guest: protocol methods keep working
# ---------------------------------------------------------------------------

async def test_guest_protocol_methods_still_work(mcp_app):
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        init = await client.post("/v1/mcp", json=rpc("initialize", {"protocolVersion": "2024-11-05"}))
        assert init.status_code == 200, init.text
        assert init.json()["result"]["protocolVersion"] == "2024-11-05"

        listing = await client.post("/v1/mcp", json=rpc("tools/list"))
        assert listing.status_code == 200, listing.text
        names = {tool["name"] for tool in listing.json()["result"]["tools"]}
        assert "chat" in names and "shell" not in names

        ping = await client.post("/v1/mcp", json=rpc("ping"))
        assert ping.json()["result"] == {}

        prompts = await client.post("/v1/mcp", json=rpc("prompts/list"))
        assert "prompts" in prompts.json()["result"]

        resources = await client.post("/v1/mcp", json=rpc("resources/list"))
        assert resources.json()["result"] == {"resources": []}

        # resources/read reaches its protocol handler (no static resources).
        read = await client.post("/v1/mcp", json=rpc("resources/read", {"uri": "test://x"}))
        assert "Resource not found" in read.json()["error"]["message"]

        discover = await client.post("/v1/mcp", json=rpc("server/discover"))
        assert "supportedVersions" in discover.json()["result"]

        for note in ("notifications/initialized", "notifications/cancelled"):
            ack = await client.post("/v1/mcp", json=rpc(note))
            assert ack.json()["result"] == {}

        # An allowed guest tool via the canonical path is unchanged.
        call = await client.post(
            "/v1/mcp", json=rpc("tools/call", {"name": "current_time", "arguments": {}})
        )
        assert call.status_code == 200, call.text
        assert call.json()["result"]["isError"] is False


async def test_guest_protocol_methods_via_messages_endpoint(mcp_app):
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        ping = await client.post("/v1/mcp/messages", json=rpc("ping"))
        assert ping.status_code == 200, ping.text
        assert ping.json()["result"] == {}

        note = await client.post("/v1/mcp/messages", json=rpc("notifications/cancelled"))
        assert note.status_code == 200, note.text
        assert note.json()["result"] == {}

        unknown = await client.post("/v1/mcp/messages", json=rpc("definitely_not_a_tool_xyz"))
        assert unknown.status_code == 404, unknown.text
        assert unknown.json()["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# Owner: legacy direct-method flow and tools/call both keep working
# ---------------------------------------------------------------------------

async def test_owner_direct_tool_method_still_executes(mcp_app, monkeypatch):
    handler = AsyncMock(return_value={"ok": True, "post_id": 42})
    monkeypatch.setitem(mcp.MCP_HANDLERS, "posts_create", handler)
    async with AsyncClient(
        transport=owner_transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        direct = await client.post(
            "/v1/mcp", json=rpc("posts_create", {"title": "hello", "status": "draft"})
        )
        assert direct.status_code == 200, direct.text
        result = direct.json()["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["post_id"] == 42
        handler.assert_awaited_once_with({"title": "hello", "status": "draft"})

        handler.reset_mock()
        canonical = await client.post(
            "/v1/mcp",
            json=rpc("tools/call", {
                "name": "posts_create",
                "arguments": {"title": "hello", "status": "draft"},
            }),
        )
        assert canonical.status_code == 200, canonical.text
        assert canonical.json()["result"]["structuredContent"]["post_id"] == 42
        handler.assert_awaited_once_with({"title": "hello", "status": "draft"})


async def test_owner_protocol_methods_still_work(mcp_app):
    async with AsyncClient(
        transport=owner_transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        init = await client.post("/v1/mcp", json=rpc("initialize", {"protocolVersion": "2024-11-05"}))
        assert init.json()["result"]["protocolVersion"] == "2024-11-05"
        ping = await client.post("/v1/mcp", json=rpc("ping"))
        assert ping.json()["result"] == {}
        listing = await client.post("/v1/mcp", json=rpc("tools/list"))
        names = {tool["name"] for tool in listing.json()["result"]["tools"]}
        assert "shell" in names


# ---------------------------------------------------------------------------
# Malformed dispatch input fails closed with JSON-RPC errors, not 500s
# ---------------------------------------------------------------------------

async def test_malformed_method_and_params_are_rejected(mcp_app, monkeypatch):
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setitem(mcp.MCP_HANDLERS, "codebase_edit", handler)
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        bad_method = await client.post(
            "/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": 123, "params": {}}
        )
        assert bad_method.json()["error"]["code"] == -32600

        bad_params = await client.post(
            "/v1/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "codebase_edit", "params": ["x"]},
        )
        assert bad_params.json()["error"]["code"] == -32602
    handler.assert_not_awaited()


async def test_authenticated_nonfull_direct_tool_method_is_forbidden(mcp_app, monkeypatch):
    """Authentication alone is not authorization (external basic auth)."""
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setitem(mcp.MCP_HANDLERS, "posts_create", handler)
    async with AsyncClient(
        transport=transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        reply = await client.post("/v1/mcp", json=rpc("posts_create", {"title": "t"}))
    assert_tool_forbidden(reply)
    handler.assert_not_awaited()


# ---------------------------------------------------------------------------
# Chain check: legacy remote endpoint and direct agent endpoints
# ---------------------------------------------------------------------------

async def test_legacy_remote_tools_call_requires_tool_authorization(mcp_app, monkeypatch):
    handler = AsyncMock(return_value={"ok": True})
    monkeypatch.setitem(mcp_remote.TOOL_HANDLERS, "cli-agents_call", handler)
    payload = rpc("tools/call", {"name": "cli-agents_call", "arguments": {"message": "hi"}})
    async with AsyncClient(transport=transport(mcp_app), base_url="https://test.invalid") as client:
        # No credentials: the legacy path is not a public-guest path.
        guest = await client.post("/_legacy_mcp_disabled", json=payload)
        assert guest.status_code == 401
    async with AsyncClient(
        transport=transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        # Authenticated but not full access: still forbidden, not executed.
        reply = await client.post("/_legacy_mcp_disabled", json=payload)
        assert_tool_forbidden(reply)
        listing = await client.post("/_legacy_mcp_disabled", json=rpc("tools/list"))
        names = {tool["name"] for tool in listing.json()["result"]["tools"]}
        assert "chat" in names
        assert "cli-agents_call" not in names and "create_post" not in names
    handler.assert_not_awaited()

    async with AsyncClient(
        transport=owner_transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        owner = await client.post("/_legacy_mcp_disabled", json=payload)
        assert owner.status_code == 200, owner.text
        assert owner.json()["result"]["isError"] is False
    handler.assert_awaited_once_with({"message": "hi"})


async def test_direct_agent_call_requires_tool_authorization(mcp_app, monkeypatch):
    from app.services.tristar.agent_controller import agent_controller

    monkeypatch.setattr(
        agent_controller, "get_agent", AsyncMock(return_value={"name": "claude"})
    )
    call_agent = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(agent_controller, "call_agent", call_agent)

    async with AsyncClient(
        transport=transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        for payload in (
            rpc("agent/call", {"message": "hi"}),
            rpc("tools/call", {"name": "agent/call", "arguments": {"message": "hi"}}),
            rpc("agent/start"),
        ):
            reply = await client.post("/mcp/claude", json=payload)
            assert reply.status_code == 403, reply.text
            assert reply.json()["error"]["data"]["code"] == "MCP_TOOL_FORBIDDEN"
        # Read-only agent discovery stays available to authenticated callers.
        init = await client.post("/mcp/claude", json=rpc("initialize"))
        assert init.status_code == 200, init.text
    call_agent.assert_not_awaited()

    async with AsyncClient(
        transport=owner_transport(mcp_app), base_url="https://test.invalid",
        auth=("test-user", "test-password"),
    ) as client:
        owner = await client.post("/mcp/claude", json=rpc("agent/call", {"message": "hi"}))
        assert owner.status_code == 200, owner.text
    call_agent.assert_awaited_once()
