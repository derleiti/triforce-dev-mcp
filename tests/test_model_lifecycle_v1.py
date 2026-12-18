import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.services import model_capabilities as mc
from app.services.model_registry import ModelInfo, ModelRegistry
from app.services.model_availability import ModelAvailabilityService

def test_expired_evidence():
    now=time.time()
    r=mc.CapabilityRecord("nvidia/test", availability="ok", probed_at=now-90000, verified_at={"chat":now-90000})
    assert r.effective_availability()=="unknown"
    assert r.verified_capabilities()==[]

def test_persistent_budget_and_cooldown(tmp_path):
    p=tmp_path/"store.json"
    s=mc.CapabilityStore(p)
    assert s.reserve_probe("nvidia",1)
    assert not mc.CapabilityStore(p).reserve_probe("nvidia",1)
    s.defer_provider("groq",300)
    assert not mc.CapabilityStore(p).reserve_probe("groq",12)

def test_runtime_error_survives_restart(tmp_path,monkeypatch):
    p=tmp_path/"store.json"
    s=mc.CapabilityStore(p)
    monkeypatch.setattr(mc,"get_store",lambda:s)
    a=ModelAvailabilityService()
    a.mark_error("nvidia/test",503,"overload")
    assert s.get("nvidia/test").effective_availability()=="error"
    monkeypatch.setattr(mc,"get_store",lambda:mc.CapabilityStore(p))
    assert not ModelAvailabilityService().is_available("nvidia/test")

def test_free_policy(monkeypatch):
    monkeypatch.setenv("CAPABILITY_FREE_PROBE_CONFIRMED","1")
    monkeypatch.setenv("CAPABILITY_FREE_PROBE_MODEL_IDS","nvidia/test")
    assert mc.confirmed_free_probe(ModelInfo("nvidia/test","nvidia"))
    assert not mc.confirmed_free_probe(ModelInfo("nvidia/test","nvidia",free_status="paid"))
    assert not mc.confirmed_free_probe(ModelInfo("nvidia/other","nvidia",free_endpoint=True))
    assert mc.confirmed_free_probe(ModelInfo("openrouter/test:free","openrouter",free_status="catalog_free"))

def test_self_report_not_verified(tmp_path,monkeypatch):
    s=mc.CapabilityStore(tmp_path/"store.json")
    now=time.time()
    s.put(mc.CapabilityRecord("openrouter/test:free",availability="ok",probed_at=now,verified_at={"chat":now},reported_capabilities=["video_gen"],reported_at=now))
    monkeypatch.setattr(mc,"get_store",lambda:s)
    r=ModelRegistry()
    r._discovery_cache=[ModelInfo("openrouter/test:free","openrouter",["chat","function_calling"],free_status="catalog_free")]
    r._project_cache()
    m=r._cache[0]
    assert m.verified_capabilities==["chat"]
    assert m.reported_capabilities==["video_gen"]
    assert "video_gen" not in m.capabilities
    assert "function_calling" in m.capabilities
    assert r.model_catalog([m])["verified_free_models"] == []
    record = s.get(m.id)
    record.configured_at = record.heartbeat_at = now
    record.heartbeat_ok = True
    assert r.model_catalog([m])["verified_free_models"] == []  # pre-profile evidence
    record.public_profile = {"schema": 1, "source": "self_report", "capabilities": ["chat"], "tasks": []}
    assert r.model_catalog([m])["verified_free_models"] == [m.id]

@pytest.mark.asyncio
async def test_empty_http_success_not_verified(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY","test")
    p=mc.ModelProber()
    p._request=AsyncMock(return_value=({"choices":[{"message":{"content":""}}]},"ok",""))
    r=await p.probe("nvidia/test","nvidia")
    assert r.availability=="error"
    assert not r.capabilities

def test_account_success_not_api_evidence(tmp_path,monkeypatch):
    s=mc.CapabilityStore(tmp_path/"store.json")
    monkeypatch.setattr(mc,"get_store",lambda:s)
    a=ModelAvailabilityService()
    a.mark_success("account:gemini/test",verified=False)
    assert not s.get("account:gemini/test").verified_capabilities()
    a.mark_success("gemini/test",verified=False)
    assert s.get("gemini/test") is None
