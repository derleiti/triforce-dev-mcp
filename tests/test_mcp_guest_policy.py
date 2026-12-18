"""Public Guest tests with synthetic requests; no provider, crawler or Helper calls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.mcp import guest_policy as policy


class FakeSharedBudget:
    """A fixed shared store, not keyed on a request or client identity."""
    def __init__(self):
        self.counters = {}
        self.calls = []

    async def eval(self, script, count, total, key, total_cap, cap, window):
        assert script == policy._RESERVE_BUDGET and count == 2
        self.calls.append((total, key))
        if self.counters.get(total, 0) >= total_cap or self.counters.get(key, 0) >= cap:
            return window
        self.counters[total] = self.counters.get(total, 0) + 1
        self.counters[key] = self.counters.get(key, 0) + 1
        return 0


@pytest.mark.asyncio
async def test_budget_has_separate_family_caps_and_one_aggregate_limit():
    redis = FakeSharedBudget()
    for family, n in {"chat": 8, "crawl": 3, "search": 9}.items():
        for _ in range(n):
            await policy.reserve_guest_budget(redis, family)
    with pytest.raises(policy.GuestPolicyError) as denied:
        await policy.reserve_guest_budget(redis, "search")
    assert denied.value.code == "MCP_GUEST_RATE_LIMIT"
    assert denied.value.retry_after == policy.WINDOW_SECONDS
    assert len({total for total, _ in redis.calls}) == 1
    assert len({family for _, family in redis.calls}) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", [None, SimpleNamespace(eval=AsyncMock(side_effect=OSError)), SimpleNamespace(eval=AsyncMock(return_value="bad"))])
async def test_shared_budget_fails_closed(backend):
    with pytest.raises(policy.GuestPolicyError, match="temporarily unavailable") as denied:
        await policy.reserve_guest_budget(backend, "crawl")
    assert denied.value.code == "MCP_GUEST_BUDGET_UNAVAILABLE"


def test_guest_arguments_bound_search_crawl_and_chat(monkeypatch):
    monkeypatch.setattr(policy, "guest_ollama_model", lambda: "ollama/example:local")
    assert policy.prepare_guest_arguments("chat", {"message": "Hello"})["max_tokens"] == 256
    assert policy.prepare_guest_arguments("search", {"query": "Weather", "mode": "auto"})["mode"] == "web"
    assert policy.prepare_guest_arguments("crawl", {"url":"https://example.invalid"})["max_pages"] == 1
    for name, args in (
        ("chat", {"message": "x", "max_tokens": 257}),
        ("chat", {"message": "x", "model": "provider/other"}),
        ("chat", {"message": "x", "tools": []}),
        ("search", {"query": "x", "synthesize": True}),
        ("search", {"query": "x", "max_results": 30}),
        ("crawl", {"url":"https://example.invalid", "max_pages": 2}),
    ):
        with pytest.raises(policy.GuestPolicyError):
            policy.prepare_guest_arguments(name, args)


def test_guest_chat_only_enables_currently_pinned_loopback_model(monkeypatch):
    from app.services import ollama_node_router
    monkeypatch.delenv("MCP_GUEST_OLLAMA_MODEL", raising=False)
    assert policy.guest_ollama_model() is None
    monkeypatch.setenv("MCP_GUEST_OLLAMA_MODEL", "ollama/gemma4:12b")
    assert policy.guest_ollama_model() is None
    monkeypatch.setenv("MCP_GUEST_OLLAMA_MODEL", "ollama/openbmb/minicpm-v4.7:35b-a3b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://example.invalid")
    assert policy.guest_ollama_model() is None
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    assert policy.guest_ollama_model() == "ollama/openbmb/minicpm-v4.7:35b-a3b"
    assert [worker.node_id for worker in ollama_node_router.ollama_candidates(policy.guest_ollama_model())] == ["hetzner"]


@pytest.mark.asyncio
async def test_guest_aliases_and_transports_share_quota(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.routes import mcp
    from app.utils.triforce_logging import multi_logger

    monkeypatch.setattr(policy, "GUEST_LIMITS", {**policy.GUEST_LIMITS, "crawl": 2})
    app = FastAPI()
    app.state.mcp_guest_quota_redis = FakeSharedBudget()
    app.include_router(mcp.router, prefix="/v1")
    crawl = AsyncMock(return_value={"job": {"id": "test-not-a-real-job"}})
    monkeypatch.setattr(mcp, "handle_crawl_url", crawl)
    monkeypatch.setattr(multi_logger, "log_mcp", AsyncMock())
    monkeypatch.setattr(multi_logger, "log_mcp_tool_call", AsyncMock())
    monkeypatch.setattr(mcp, "record_mcp_call", lambda *args, **kwargs: None)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.10", 1234)), base_url="http://test") as client:
        for i, method, params, endpoint in [
            (1, "tools/call", {"name":"crawl","arguments":{"url":"https://example.invalid"}}, "/v1/mcp"),
            (2, "crawl_url", {"url":"https://example.invalid"}, "/v1/mcp/messages"),
            (3, "tools/call", {"name":"crawl_url","arguments":{"url":"https://example.invalid"}}, "/v1/mcp"),
        ]:
            response = await client.post(endpoint, json={"jsonrpc":"2.0","id":i,"method":method,"params":params})
            payload = response.json()["result"]
            assert payload["isError"] is (i == 3)
            if i == 3:
                assert payload["structuredContent"]["code"] == "MCP_GUEST_RATE_LIMIT"
        denied = await client.post("/v1/mcp", json={"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"status"}})
        assert denied.json()["result"]["structuredContent"]["code"] == "MCP_TOOL_FORBIDDEN"
    assert crawl.await_count == 2
    assert all(call.args[0]["max_pages"] == 1 for call in crawl.await_args_list)


@pytest.mark.asyncio
async def test_guest_chat_and_owner_take_separate_paths(monkeypatch):
    from starlette.requests import Request
    from app.routes import client_chat, mcp

    monkeypatch.setattr(policy, "guest_ollama_model", lambda: "ollama/example:local")
    direct = AsyncMock(return_value={"choices": [{"message": {"content": "Hello"}}]})
    generic = AsyncMock(return_value={"response": "owner-routing-preserved"})
    monkeypatch.setattr(client_chat, "call_ollama", direct)
    monkeypatch.setitem(mcp.MCP_HANDLERS, "chat", generic)
    request = Request({"type":"http","path":"/v1/mcp","app":SimpleNamespace(
        state=SimpleNamespace(mcp_guest_quota_redis=FakeSharedBudget())),
        "headers":[]})
    request.state.mcp_auth_method = "public_guest"
    result = await mcp.handle_tools_call({"name":"chat","arguments":{"message":"Hi","max_tokens":32}}, request)
    assert result["structuredContent"]["response"] == "Hello"
    assert direct.await_args.kwargs["allow_model_fallback"] is False
    assert direct.await_args.kwargs["trust_env"] is False
    assert direct.await_args.kwargs["max_tokens"] == 32
    assert direct.await_args.kwargs["tools"] is None
    generic.assert_not_awaited()
    request.scope["app"].state.mcp_guest_quota_redis = None
    result = await mcp.handle_tools_call({"name":"chat","arguments":{"message":"Hi"}}, request)
    assert result["structuredContent"]["code"] == "MCP_GUEST_BUDGET_UNAVAILABLE"
    assert direct.await_count == 1

    owner = Request({"type":"http","path":"/v1/mcp/triforce","headers":[]})
    owner.state.mcp_auth_method = "dev_oauth"
    owner.state.mcp_auth_full_access = True
    result = await mcp.handle_tools_call({"name":"chat","arguments":{"message":"Hi"}}, owner)
    assert result["structuredContent"]["response"] == "owner-routing-preserved"
    generic.assert_awaited_once()


@pytest.mark.asyncio
async def test_guest_pairing_notification_exposes_only_lease_capabilities(monkeypatch):
    from starlette.requests import Request
    from app.routes import mcp
    from app.services import mcp_workspace_bridge as bridge
    from app.utils.triforce_logging import multi_logger

    session_id = "guest-pair-notification-unit-test"
    session = mcp._get_session(session_id)
    session["initialized"] = True
    mock_binding = {}

    async def simulate_pair(request, name, arguments):
        assert name == "workspace_pair"
        mock_binding.update(mode="read_only", capabilities=["file_read", "file_edit"])
        return mcp._build_tool_result({"ok": True})

    monkeypatch.setattr(bridge, "get_workspace_lease", lambda sid: mock_binding or None)
    monkeypatch.setattr(bridge, "call_workspace_tool", simulate_pair)
    monkeypatch.setattr(multi_logger, "log_mcp", AsyncMock())
    request = Request({"type":"http","path":"/v1/mcp","headers":[]})
    request.state.mcp_auth_method = "public_guest"
    request.state.mcp_session_id = session_id
    try:
        before = await mcp.handle_tools_list({}, request)
        assert not {tool["name"] for tool in before["tools"]} & {"file_read", "file_edit"}
        pair = await mcp._process_mcp_request(
            {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"workspace_pair","arguments":{"code":"synthetic"}}},
            request, session_id,
        )
        assert pair["result"]["isError"] is False
        assert session["queue"].get_nowait()["method"] == "notifications/tools/list_changed"
        after = await mcp.handle_tools_list({}, request)
        names = {tool["name"] for tool in after["tools"]}
        assert "file_read" in names and "file_edit" not in names and "status" not in names
        for group in after["inventories"].values():
            assert {item["name"] for item in group["tools"]} <= names
    finally:
        mcp._mcp_sessions.pop(session_id, None)
