"""Regression tests for the staged, cost-safe catalog corrections."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.routes import client_chat as c
from app.services import model_capabilities as mc
from app.services.model_registry import ModelInfo


def test_gemini_requires_explicit_project_confirmation(monkeypatch):
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "synthetic")
    monkeypatch.setattr(c.registry, "_cache", [ModelInfo(id="gemini/"+i, provider="gemini", capabilities=["chat"]) for i in ("gemini-3.8-flash", "gemini-4-argon", "gemini-3.1-flash-lite")])
    monkeypatch.delenv("TRIFORCE_GEMINI_FREE_CONFIRMED", raising=False)
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_MODEL_IDS",
                       "gemini/gemini-3.8-flash,gemini/gemini-4-argon")
    assert not c.is_registered_free_model("gemini/gemini-3.8-flash")
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_CONFIRMED", "true")
    assert c.is_registered_free_model("gemini/gemini-3.8-flash")
    assert not c.is_guest_free_model("gemini/gemini-3.8-flash")
    assert not c.is_registered_free_model("gemini/gemini-4-argon")
    assert not c.is_registered_free_model("gemini/gemini-3.1-flash-lite")


@pytest.mark.asyncio
async def test_free_catalog_does_not_reinsert_failed_ollama(monkeypatch):
    bad = "ollama/glm-5.3-flash:cloud"
    good = "ollama/gemma4:cloud"
    rows = [ModelInfo(id=m,provider="ollama",capabilities=["chat"],availability="ok") for m in (bad,good)]
    monkeypatch.setattr(c.registry,"list_models",AsyncMock(return_value=rows))
    monkeypatch.setattr(c,"get_user_and_tier_from_headers",lambda *a:("anonymous",c.UserTier.GUEST))
    monkeypatch.setenv("TRIFORCE_OLLAMA_FREE_CONFIRMED", "1")
    monkeypatch.setenv("TRIFORCE_OLLAMA_FREE_MODEL_IDS", f"{bad},{good}")
    monkeypatch.setattr(c.availability_service,"is_available",lambda model: model != bad)
    result = await c.get_client_models()
    assert bad not in result.models
    assert good in result.models
    assert result.model_count==len(result.models)==len(result.model_details)


@pytest.mark.asyncio
async def test_explicit_denied_free_model_does_not_dispatch(monkeypatch):
    monkeypatch.setattr(c,"get_user_and_tier_from_headers",lambda *a:("anonymous",c.UserTier.GUEST))
    monkeypatch.setattr(c.registry,"list_models",AsyncMock(return_value=[]))
    dispatch=AsyncMock(side_effect=AssertionError("Unexpected inference"))
    monkeypatch.setattr(c,"call_ollama",dispatch)
    monkeypatch.setattr(c,"call_registered_model",dispatch)
    request=c.ChatRequest(model="openai/not-free",message="hello")
    for endpoint in (c.client_chat,c.client_chat_stream):
        with pytest.raises(HTTPException) as exc:
            await endpoint(request,authorization=None,x_user_id=None)
        assert exc.value.status_code==403
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_ollama_402_no_model_fallback_and_marks_failure(monkeypatch):
    from app.services import ollama_node_router as routing
    attempted=[]
    class Client:
        async def __aenter__(self):return self
        async def __aexit__(self,*a):pass
        async def post(self,url,json):
            attempted.append(json["model"])
            return SimpleNamespace(status_code=402,text="payment required")
    monkeypatch.setattr(c.httpx,"AsyncClient",lambda *a,**kw:Client())
    monkeypatch.setattr(routing,"ollama_candidates",lambda name:[SimpleNamespace(base_url="http://mock.invalid",node_id="mock"),SimpleNamespace(base_url="http://second.invalid",node_id="second")])
    if hasattr(routing, "private_local_model"):
        monkeypatch.setattr(routing,"private_local_model",lambda name:False)
    from unittest.mock import Mock
    mark=Mock()
    monkeypatch.setattr(c.availability_service,"mark_error",mark)
    model="ollama/glm-5.3-flash:cloud"
    with pytest.raises(HTTPException) as exc:
        await c.call_ollama(model,[{"role":"user","content":"ping"}],allow_model_fallback=False)
    assert exc.value.status_code==402
    assert attempted==["glm-5.3-flash:cloud"]
    mark.assert_called_once_with(model,402,"upstream rejected request")


@pytest.mark.asyncio
async def test_free_capability_refresh_never_probes_ollama_cloud(monkeypatch,tmp_path):
    monkeypatch.setattr(mc,"fetch_declared_maps",AsyncMock(return_value={}))
    probe=AsyncMock(side_effect=AssertionError("Unexpected inference"))
    monkeypatch.setattr(mc.ModelProber,"probe",probe)
    store=mc.CapabilityStore(tmp_path/"capabilities.json")
    models=[SimpleNamespace(id="ollama/glm-5.3-flash:cloud",provider="ollama",capabilities=["chat"])]
    stats=await mc.refresh_capabilities(models,store,mode="free",force=True)
    assert stats["probed"]==0
    assert stats["skipped_probe"]==1
    probe.assert_not_called()

@pytest.mark.asyncio
async def test_runtime_success_visible_to_clients(monkeypatch):
    name = "openrouter/vendor/test:free"
    row = ModelInfo(id=name, provider="openrouter", capabilities=["chat", "tools"],
                    availability="unknown", free_status="catalog_free", pricing={"prompt":"0","completion":"0"}, pricing_checked_at=time.time())
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=[row]))
    monkeypatch.setattr(c, "get_user_and_tier_from_headers", lambda *a: ("demo",c.UserTier.REGISTERED))
    monkeypatch.setattr(c.availability_service,"get_all_status",lambda: {
        name: {"status":"available","available":True}})
    result=await c.get_client_models()
    detail=next(d for d in result.model_details if d["id"]==name)
    assert detail["availability"]=="ok" and detail["availability_source"]=="runtime"
    assert detail["free_badge"] is True
    assert row.availability=="unknown"

@pytest.mark.asyncio
async def test_ollama_stream_failure_recorded(monkeypatch):
    name="ollama/glm-5.3-flash:cloud"
    monkeypatch.setenv("TRIFORCE_OLLAMA_FREE_CONFIRMED", "1")
    monkeypatch.setenv("TRIFORCE_OLLAMA_FREE_MODEL_IDS", name)
    monkeypatch.setattr(c.registry,"list_models",AsyncMock(return_value=[ModelInfo(id=name,provider="ollama",capabilities=["chat"])]))
    monkeypatch.setattr(c, "get_user_and_tier_from_headers", lambda *a: ("anonymous",c.UserTier.GUEST))
    async def failed(*a, **kw):
        raise HTTPException(402,"payment required")
        yield ""
    from unittest.mock import Mock
    mark=Mock()
    monkeypatch.setattr(c,"_stream_ollama_text",failed)
    monkeypatch.setattr(c.availability_service,"mark_error",mark)
    result=await c.client_chat_stream(c.ChatRequest(model=name,message="ping"),authorization=None,x_user_id=None)
    data=[line async for line in result.body_iterator]
    assert "402" in data[-1]
    mark.assert_called_once_with(name,402,"payment required")

def test_current_error_overrides_legacy_working_id():
    from app.services.model_availability import ModelAvailabilityService
    svc=ModelAvailabilityService()
    name="gemini/gemini-2.5-flash"
    assert svc.is_available(name)
    svc.mark_error(name,403,"rejected")
    assert not svc.is_available(name)
    svc.mark_success(name)
    assert svc.is_available(name)
