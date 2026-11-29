"""No real provider calls; isolated free catalog, adapter and quota contracts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.routes import client_chat as c
from app.services import provider_chat as p
from app.services.free_model_policy import evaluate
from app.services.free_quota import QuotaExceeded, QuotaLedger
from app.services.model_availability import ModelAvailabilityService
from app.services.model_registry import ModelInfo

OR = "openrouter/nvidia/nemotron-3.5-lightning:free"
GROQ = "groq/test"
MESSAGES = [{"role": "user", "content": "hello"}]


def row(name=OR, **kw):
    data = dict(id=name, provider=name.split("/")[0], capabilities=["chat"],
                pricing={"prompt": "0", "completion": "0", "request": "0"},
                pricing_checked_at=time.time(), free_status="catalog_free")
    data.update(kw)
    return ModelInfo(**data)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    from app.services import free_model_policy as policy
    avail = ModelAvailabilityService()
    monkeypatch.setattr(policy, "availability_service", avail)
    monkeypatch.setattr(c, "availability_service", avail)
    monkeypatch.setattr(c.tier_service, "free_quota", QuotaLedger(tmp_path / "quota.sqlite3"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-not-a-real-key")
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-not-a-real-key")
    monkeypatch.setattr(p, "get_settings", lambda: SimpleNamespace(
        openrouter_api_key="synthetic-not-a-real-key",
        openrouter_base_url="https://mock.invalid/v1",
    ))
    # Deny unexpected outbound HTTP, including metadata.
    def deny(*args, **kwargs):
        raise AssertionError("Unexpected HTTP client")
    monkeypatch.setattr(p.httpx, "AsyncClient", deny)
    return avail


@pytest.mark.parametrize("changes", [
    {"pricing": {"prompt": "0"}},
    {"pricing": {"prompt": "0", "completion": "0", "image": "0.01"}},
    {"pricing": {"prompt": "0", "completion": None}},
    {"pricing": {"prompt": "NaN", "completion": "0"}},
    {"pricing": {"prompt": "-1", "completion": "0"}},
    {"pricing_checked_at": None},
    {"pricing_checked_at": 1.0},
    {"free_status": "paid"},
    {"free_status": "unknown"},
    {"capabilities": ["embedding"]},
    {"provider": "groq"},
])
def test_missing_stale_or_nonzero_price_denied(changes):
    assert not evaluate(row(**changes), "registered").routable


def test_guest_opt_in_and_no_paid_suffix_guess(monkeypatch):
    assert evaluate(row(), "registered").routable
    assert not evaluate(row(), "guest").routable
    monkeypatch.setenv("TRIFORCE_OPENROUTER_GUEST_ENABLED", "1")
    assert evaluate(row(), "guest").routable
    assert not evaluate(row("openrouter/vendor/paid"), "guest").routable


@pytest.mark.parametrize("status, quota", [(402, "quota_exhausted"), (429, "rate_limited")])
def test_provider_error_overrides_free_metadata(isolated, status, quota):
    isolated.mark_error(OR, status, "upstream rejected")
    decision = evaluate(row(), "registered")
    assert not decision.routable
    assert decision.quota_status == quota
    assert decision.retry_after


@pytest.mark.asyncio
@pytest.mark.parametrize("error_status", [None, 402, 429, 503])
async def test_openrouter_chat_guard_no_paid_fallback(monkeypatch, error_status):
    calls = []
    async def fake_post(provider, url, headers, payload, timeout):
        calls.append(payload)
        if error_status:
            raise HTTPException(error_status, "mock rejection")
        return {"model": OR.removeprefix("openrouter/"),
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"total_tokens": 3, "cost": 0}}
    monkeypatch.setattr(p, "_post", fake_post)
    if error_status:
        with pytest.raises(HTTPException) as err:
            await p.chat_completion(row(), OR, MESSAGES)
        assert err.value.status_code == error_status
    else:
        result = await p.chat_completion(row(), OR, MESSAGES)
        assert result["content"] == "ok"
    assert len(calls) == 1
    guard = calls[0]
    assert guard["provider"]["max_price"] == dict(prompt=0, completion=0, request=0, image=0)
    assert guard["provider"]["allow_fallbacks"] is False
    assert all(item["enabled"] is False for item in guard["plugins"])
    assert "models" not in guard


@pytest.mark.parametrize("data", [
    {"model": "vendor/paid", "usage": {"cost": 0}},
    {"model": OR.removeprefix("openrouter/"), "usage": {"cost": "0.01"}},
    {"model": OR.removeprefix("openrouter/"), "usage": {"cost": "NaN"}},
])
def test_reject_unexpected_model_or_cost(data):
    with pytest.raises(HTTPException) as err:
        p._check_openrouter_free_response(OR.removeprefix("openrouter/"), data)
    assert err.value.status_code == 502


@pytest.mark.asyncio
async def test_stream_guard(monkeypatch):
    async def fake_stream(provider, url, headers, payload, timeout, event_text):
        assert payload["stream"] is True
        assert payload["stream_options"]["include_usage"] is True
        assert payload["provider"]["max_price"]["prompt"] == 0
        assert payload["provider"]["allow_fallbacks"] is False
        yield "ok"
    monkeypatch.setattr(p, "_stream_sse_request", fake_stream)
    assert [s async for s in p.stream_completion(row(), OR, MESSAGES)] == ["ok"]


def test_paid_request_unchanged():
    payload = {"model": "vendor/paid", "messages": MESSAGES}
    assert not p._apply_openrouter_free_guard(payload)
    assert payload == {"model": "vendor/paid", "messages": MESSAGES}


def test_parallel_quota_and_restart(tmp_path):
    ledger = QuotaLedger(tmp_path / "atomic.sqlite3")
    def reserve(_):
        try:
            return ledger.reserve("registered@example.test", 10, 100)
        except QuotaExceeded:
            return None
    with ThreadPoolExecutor(max_workers=16) as pool:
        ids = list(pool.map(reserve, range(64)))
    accepted = [i for i in ids if i]
    assert len(accepted) == 10
    fresh = QuotaLedger(ledger.path)
    assert fresh.used("registered@example.test") == 100
    fresh.settle(accepted[0], 2)
    fresh.settle(accepted[0], 0)  # idempotent
    assert ledger.used("registered@example.test") == 92
    fresh.settle(accepted[1], None)
    assert ledger.used("registered@example.test") == 92
    with pytest.raises(QuotaExceeded):
        fresh.reserve("registered@example.test", 9, 100)
    assert fresh.used("another@example.test") == 0


@pytest.mark.asyncio
async def test_shared_quota_cross_provider_chat_and_stream(monkeypatch):
    rows = [row(), row(GROQ, free_status="unknown")]
    monkeypatch.setenv("TRIFORCE_GROQ_FREE_CONFIRMED", "1")
    monkeypatch.setenv("TRIFORCE_GROQ_FREE_MODEL_IDS", GROQ)
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(c.registry, "get_model", AsyncMock(side_effect=lambda name: next(m for m in rows if m.id == name)))
    monkeypatch.setattr(c, "get_user_and_tier_from_headers", lambda *a: ("u", c.UserTier.REGISTERED))
    dispatch = AsyncMock(return_value={"choices": [{"message": {"content": "ok"}}], "usage":{"total_tokens": 100}})
    monkeypatch.setattr(c, "call_registered_model", dispatch)
    await c.client_chat(c.ChatRequest(model=OR, message="hi"), None, None, None, "")
    assert c.tier_service.free_quota.used("u") == 100
    await c.client_chat(c.ChatRequest(model=GROQ, message="hi"), None, None, None, "")
    assert c.tier_service.free_quota.used("u") == 200
    async def fake_stream(*a, **k):
        yield "ok"
    monkeypatch.setattr(c, "stream_completion", fake_stream)
    stream = await c.client_chat_stream(c.ChatRequest(model=OR, message="hi"), None, None)
    events = [json.loads(item) async for item in stream.body_iterator]
    assert events[-1]["type"] == "done"
    assert c.tier_service.free_quota.used("u") > 200
    with pytest.raises(HTTPException) as err:
        await c.client_chat(c.ChatRequest(model=GROQ, message="hi", max_tokens=100000), None, None, None, "")
    assert err.value.status_code == 429
    assert dispatch.await_count == 2


@pytest.mark.asyncio
async def test_quota_error_fails_closed_without_dispatch(monkeypatch):
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=[row()]))
    monkeypatch.setattr(c, "get_user_and_tier_from_headers", lambda *a: ("u", c.UserTier.REGISTERED))
    monkeypatch.setattr(c.tier_service.free_quota, "reserve", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    dispatch = AsyncMock()
    monkeypatch.setattr(c, "call_registered_model", dispatch)
    with pytest.raises(HTTPException) as err:
        await c.client_chat(c.ChatRequest(model=OR, message="hi"), None, None, None, "")
    assert err.value.status_code == 503
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_guest_budget_cannot_be_reset_by_header(monkeypatch):
    monkeypatch.setenv("TRIFORCE_OPENROUTER_GUEST_ENABLED", "1")
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=[row()]))
    monkeypatch.setattr(c, "call_registered_model", AsyncMock(return_value={
        "choices": [{"message":{"content":"ok"}}], "usage":{"total_tokens":100}}))
    await c.client_chat(c.ChatRequest(model=OR, message="hi"), None, "fake1", None, "")
    await c.client_chat(c.ChatRequest(model=OR, message="hi"), None, "fake2", None, "")
    assert c.tier_service.free_quota.used("anonymous") == 200
    assert c.tier_service.free_quota.used("fake1") == 0
