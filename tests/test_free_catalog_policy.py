from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from app.routes import client_chat as c
from app.services import free_catalog_policy as policy, provider_chat as pc
from app.services.model_registry import ModelInfo

def entry(mid, *, availability="unknown", price="unknown", caps=None, free_endpoint=False):
    return ModelInfo(id=mid, provider=mid.split("/",1)[0], availability=availability,
                     free_status=price, capabilities=caps or ["chat"], free_endpoint=free_endpoint)

@pytest.fixture
def registry(monkeypatch):
    for name in ("OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "NVIDIA_API_KEY", "GOOGLE_AI_STUDIO_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(name,"test-not-real")
    monkeypatch.delenv("TRIFORCE_FREE_QUOTA_MODEL_IDS",raising=False)
    monkeypatch.delenv("TRIFORCE_FREE_QUOTA_VALID_UNTIL",raising=False)
    monkeypatch.setattr(c.free_policy,"google_configured",lambda:True)
    monkeypatch.setattr(c.availability_service,"is_available",lambda _:True)
    rows=[
        entry("ollama/glm-5.3-flash:cloud",availability="ok"),
        entry("ollama/openbmb/minicpm-v4.7:1b",availability="ok",price="catalog_free"),
        entry("openrouter/vendor/test:free",price="catalog_free"),
        entry("openrouter/vendor/paid:free",price="paid"),
        entry("openrouter/vendor/unknown:free"),
        entry("openrouter/vendor/test:paid",price="paid"),
        entry("gemini/gemma-4-31b-it"),
        entry("gemini/gemini-3.8-flash"),
        entry("gemini/gemini-4-argon"),
        entry("groq/openai/gpt-oss-120b",availability="ok"),
        entry("nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",availability="ok",free_endpoint=True),
        entry("mistral/mistral-large-latest"),
    ]
    async def list_models(*a,**kw):return rows
    async def get_model(mid):return next((m for m in rows if m.id==mid),None)
    monkeypatch.setattr(c.registry,"list_models",list_models)
    monkeypatch.setattr(c.registry,"get_model",get_model)
    monkeypatch.setattr(c.availability_service,"filter_available",lambda ids:list(ids))
    monkeypatch.setattr(c,"is_public_free_nvidia_model",lambda _:False)
    return rows

@pytest.mark.asyncio
@pytest.mark.parametrize("tier",list(c.UserTier))
async def test_login_dependent_catalog_and_legacy_shape(monkeypatch,registry,tier):
    monkeypatch.setattr(c,"get_user_and_tier_from_headers",lambda *a:("test-user",tier))
    legacy=await c.get_client_models(None,None)
    restricted=await c.get_client_models(None,None,free_only=True)
    assert legacy.tier==restricted.tier==tier.value
    assert legacy.backend==restricted.backend
    assert legacy.model_count==len(legacy.models)
    assert restricted.model_count==restricted.strict_free_count==len(restricted.models)
    assert restricted.free_only and not legacy.free_only
    assert set(restricted.models)<=set(legacy.models)
    assert set(restricted.models)=={r["id"] for r in restricted.model_details}
    assert all(r["eligible_for_tier"] and r["strict_free_eligible"] for r in restricted.model_details)
    assert "ollama/glm-5.3-flash:cloud" in legacy.models
    if tier==c.UserTier.GUEST:
        assert restricted.models==[]
        assert "gemini/gemma-4-31b-it" not in legacy.models
    else:
        assert set(restricted.models)=={"ollama/openbmb/minicpm-v4.7:1b","openrouter/vendor/test:free","gemini/gemma-4-31b-it"}
        assert "groq/openai/gpt-oss-120b" in legacy.models
        assert "gemini/gemma-4-31b-it" in legacy.models
    if tier in (c.UserTier.PRO,c.UserTier.ENTERPRISE):
        assert "gemini/gemini-4-argon" in legacy.models
    else:
        assert "gemini/gemini-4-argon" not in legacy.models

def test_operator_quota_is_explicit_exact_and_expiring(monkeypatch,registry):
    m="gemini/gemini-3.8-flash"
    today=datetime.now(timezone.utc).date()
    monkeypatch.setenv("TRIFORCE_FREE_QUOTA_MODEL_IDS",m+",gemini/gemini-4-argon")
    monkeypatch.setenv("TRIFORCE_FREE_QUOTA_VALID_UNTIL",str(today-timedelta(days=1)))
    assert not policy.quota_confirmed(m)
    monkeypatch.setenv("TRIFORCE_FREE_QUOTA_VALID_UNTIL",str(today+timedelta(days=2)))
    assert policy.quota_confirmed(m)
    assert not policy.quota_confirmed("gemini/gemini-4-argon")
    assert c.is_registered_free_model(m)
    assert not c.is_guest_free_model(m)
    assert c.strict_free_eligible(entry(m),c.UserTier.REGISTERED)
    monkeypatch.setattr(c.free_policy,"google_configured",lambda:False)
    assert not c.strict_free_eligible(entry(m),c.UserTier.REGISTERED)

@pytest.mark.asyncio
async def test_strict_rejects_before_provider_and_preserves_native_tool_contract(monkeypatch,registry):
    monkeypatch.setattr(c,"get_user_and_tier_from_headers",lambda *a:("test",c.UserTier.REGISTERED))
    monkeypatch.setattr(c.tier_service,"check_token_limit",lambda *a:{"allowed":True})
    monkeypatch.setattr(c.tier_service,"track_tokens",lambda *a:None)
    calls=[]
    async def fake(model,**kw):
        calls.append((model,kw))
        return {"choices":[{"message":{"content":"ok","tool_calls":[]}}],"usage":{"total_tokens":1}}
    monkeypatch.setattr(c,"call_registered_model",fake)
    monkeypatch.setattr(c,"call_ollama",fake)
    for model in (None,"gemini/gemini-4-argon","gemini/gemini-3.8-flash",
                  "openrouter/vendor/paid:free","openrouter/vendor/unknown:free","ollama/glm-5.3-flash:cloud"):
        for route in (c.client_chat,c.client_chat_stream):
            with pytest.raises(HTTPException) as error:
                req=c.ChatRequest(message="test",model=model,free_only=True)
                if route is c.client_chat:await route(req,None,None,None,"")
                else:await route(req,None,None)
            assert error.value.status_code in (400,403)
    assert calls==[]
    req=c.ChatRequest(message="test",model="openrouter/vendor/test:free",free_only=True,
                      tools=[{"type":"function","function":{"name":"ping","parameters":{"type":"object"}}}])
    res=await c.client_chat(req,None,None,None,"")
    assert res.model==req.model and res.tier=="registered" and calls[0][1]["tools"]==req.tools
    async def failure(*args,**kw):raise HTTPException(429,"quota")
    monkeypatch.setattr(c,"call_registered_model",failure)
    with pytest.raises(HTTPException) as error:await c.client_chat(req,None,None,None,"")
    assert error.value.status_code==429

@pytest.mark.asyncio
async def test_openrouter_price_cap_for_free_chat_and_stream(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY","test-not-real")
    seen=[]
    async def post(provider,url,headers,payload,timeout):
        seen.append(payload)
        return {"choices":[{"message":{"content":"ok"}}]}
    async def stream(provider,url,headers,payload,timeout,parser):
        seen.append(payload)
        yield "ok"
    monkeypatch.setattr(pc,"_post",post)
    monkeypatch.setattr(pc,"_stream_sse_request",stream)
    info=SimpleNamespace(provider="openrouter")
    for model in ("openrouter/vendor/test:free","openrouter/openrouter/free","openrouter/vendor/paid"):
        await pc.chat_completion(info,model,[{"role":"user","content":"hi"}],max_tokens=8)
        assert [x async for x in pc.stream_completion(info,model,[{"role":"user","content":"hi"}],max_tokens=8)]==["ok"]
    for p in seen[:4]:assert p["provider"]["max_price"]=={"prompt":0,"completion":0}
    for p in seen[4:]:assert "max_price" not in p.get("provider",{})

def test_http_catalog_auth_boundary(monkeypatch,registry):
    from app.routes import client_auth
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app=FastAPI()
    app.include_router(c.router,prefix="/v1")
    # Use real signed JWT handling in the isolated test process.
    monkeypatch.setattr(client_auth,"USER_REGISTRY",{})
    monkeypatch.setattr(client_auth,"CLIENT_REGISTRY",{})
    monkeypatch.setattr(client_auth,"ACTIVE_SESSIONS",{})
    with TestClient(app) as client:
        for tier in c.UserTier:
            auth={"Authorization":"Bearer "+client_auth.create_jwt_token("test-client",tier.value,email="test@example.test")}
            r=client.get("/v1/client/models?free_only=true",headers=auth)
            assert r.status_code==200
            body=r.json()
            assert body["tier"]==tier.value and body["free_only"] is True
            assert ("gemini/gemma-4-31b-it" in body["models"])==(tier!=c.UserTier.GUEST)
        spoof=client.get("/v1/client/models?free_only=true",headers={"X-User-ID":"test@example.test"})
        assert spoof.status_code==200 and spoof.json()["tier"]=="guest"
        bad=client.get("/v1/client/models?free_only=true",headers={"Authorization":"Bearer invalid"})
        assert bad.status_code==401
        expired=client_auth.create_jwt_token("expired","pro",email="test@example.test",expires_hours=-1)
        assert client.get("/v1/client/models?free_only=true",headers={"Authorization":"Bearer "+expired}).status_code==401
