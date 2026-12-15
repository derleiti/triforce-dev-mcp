import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from app.services import guest_provider_budget as budget
from app.routes import client_chat as c

@pytest.fixture
def configured(monkeypatch):
    for provider in ("OPENROUTER","NVIDIA"):
        for suffix,value in (("ZERO_OVERAGE_CONFIRMED","1"),("RPM","2"),("DAILY","3")):
            monkeypatch.setenv("TRIFORCE_GUEST_"+provider+"_"+suffix,value)
    monkeypatch.setenv("TRIFORCE_GUEST_BUDGET_REDIS_URL","redis://mock.invalid")
    monkeypatch.setenv("OPENROUTER_API_KEY","synthetic")
    monkeypatch.setenv("TRIFORCE_GUEST_OPENROUTER_MODEL_IDS","openrouter/test/model:free")
    row=SimpleNamespace(id="openrouter/test/model:free",provider="openrouter",capabilities=["chat"],free_status="catalog_free")
    monkeypatch.setattr(c.registry,"_cache",[row])
    monkeypatch.setattr(c.registry,"_cache_expiry",time.time()+60)
    monkeypatch.setattr(c.availability_service,"is_available",lambda m:True)
    return row

def test_explicit_free_and_fresh_only(configured,monkeypatch):
    assert c.is_guest_free_model(configured.id)
    assert not c.is_guest_free_model("openrouter/openrouter/free")
    assert not c.is_guest_free_model("openrouter/test/paid")
    configured.free_status="paid"
    assert not c.is_guest_free_model(configured.id)
    configured.free_status="catalog_free"
    monkeypatch.setattr(c.registry,"_cache_expiry",0)
    assert not c.is_guest_free_model(configured.id)
    monkeypatch.setattr(c.registry,"_cache_expiry",time.time()+60)
    monkeypatch.delenv("TRIFORCE_GUEST_OPENROUTER_ZERO_OVERAGE_CONFIRMED")
    assert not c.is_guest_free_model(configured.id)

@pytest.mark.asyncio
async def test_reserve_fail_closed(configured,monkeypatch):
    import redis.asyncio
    mock=SimpleNamespace(eval=AsyncMock(return_value=0),aclose=AsyncMock())
    monkeypatch.setattr(redis.asyncio,"from_url",lambda *a,**k:mock)
    for result,status in [(0,429),(RuntimeError("unavailable"),503)]:
        mock.eval.side_effect=result if isinstance(result,Exception) else None
        mock.eval.return_value=0
        with pytest.raises(HTTPException) as exc:
            await budget.reserve("openrouter",[{"content":"hello"}],32)
        assert exc.value.status_code==status
    mock.eval.side_effect=None
    mock.eval.return_value=1
    await budget.reserve("openrouter",[{"content":"hello"}],32)
    with pytest.raises(HTTPException) as exc:
        await budget.reserve("openrouter",[{"content":[{"type":"image_url"}]}],32)
    assert exc.value.status_code==400

@pytest.mark.asyncio
async def test_both_routes_block_before_dispatch(configured,monkeypatch):
    monkeypatch.setattr(c,"get_user_and_tier_from_headers",lambda *a:("anonymous",c.UserTier.GUEST))
    monkeypatch.setattr(c.tier_service,"check_token_limit",lambda *a:{"allowed":True})
    monkeypatch.setattr(budget,"reserve",AsyncMock(side_effect=HTTPException(429,"budget")))
    dispatch=AsyncMock(side_effect=AssertionError("unexpected upstream call"))
    monkeypatch.setattr(c,"call_registered_model",dispatch)
    monkeypatch.setattr(c,"stream_completion",dispatch)
    for endpoint in (c.client_chat,c.client_chat_stream):
        with pytest.raises(HTTPException) as exc:
            await endpoint(c.ChatRequest(model=configured.id,message="hi"),authorization=None,x_user_id=None)
        assert exc.value.status_code==429
    dispatch.assert_not_called()
