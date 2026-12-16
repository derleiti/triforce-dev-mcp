import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.routes import client_chat as api
from app.services import free_catalog as fc, google_genai as google, model_capabilities as mc
from app.services.model_registry import ModelInfo


@pytest.fixture
def setup(monkeypatch, tmp_path):
    store = mc.CapabilityStore(tmp_path / "health.json")
    monkeypatch.setattr(mc, "get_store", lambda: store)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "openrouter")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "12")
    entry = ModelInfo("openrouter/test:free", "openrouter", capabilities=["chat"], free_status="catalog_free")
    replies = []
    calls = []

    async def post(self, url, json, **kwargs):
        assert json["provider"]["max_price"] == {"prompt": 0, "completion": 0}
        assert not json["provider"]["allow_fallbacks"]
        calls.append(json["messages"][0]["content"])
        if calls[-1] == fc.HEARTBEAT:
            assert json["max_tokens"] == 8
        code, answer = replies.pop(0)
        return httpx.Response(code, json={"choices": [{"message": {"content": answer}}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return store, entry, replies, calls


CONFIG_OK = (200, '{"capabilities":["vision","chat","tools"],"tasks":["dialogue","storytelling"]}')
OK = (200, "OK")


@pytest.mark.asyncio
async def test_admission_persistence_removal_and_recovery(setup):
    store, entry, replies, calls = setup
    replies.extend([CONFIG_OK, OK, (429, ""), CONFIG_OK, OK])
    await fc.refresh_public([entry], store, "available", 8)
    assert calls == [fc.CONFIG, fc.HEARTBEAT]
    store = mc.CapabilityStore(store.path)
    store.record_runtime(entry.id, "error")
    assert fc.active(entry, store)
    await fc.refresh_public([entry], store, "available", 8)
    assert len(calls) == 2
    store.get(entry.id).heartbeat_at -= 7201
    await fc.refresh_public([entry], store, "available", 8)
    assert not fc.active(entry, store)
    store.record_runtime(entry.id, "ok")
    assert not fc.active(entry, store)
    await fc.refresh_public([entry], store, "available", 8)
    assert len(calls) == 3
    store.get(entry.id).heartbeat_at -= 7201
    await fc.refresh_public([entry], store, "available", 8)
    assert calls[-2:] == [fc.CONFIG, fc.HEARTBEAT]
    assert fc.active(entry, store)


@pytest.mark.asyncio
@pytest.mark.parametrize("outputs", [
    [(200, "hello")], [CONFIG_OK, (201, "OK")], [CONFIG_OK, (200, "")],
    [CONFIG_OK, (200, "unrelated")], [CONFIG_OK, (404, "")], [(200, '{"chat":1}')],
])
async def test_no_false_admission(setup, outputs):
    store, entry, replies, calls = setup
    replies.extend(outputs)
    await fc.refresh_public([entry], store, "available", 8)
    assert len(calls) == len(outputs)
    assert not fc.active(entry, store)


@pytest.mark.asyncio
async def test_no_budget_no_demotion(setup, monkeypatch):
    store, entry, replies, calls = setup
    monkeypatch.setenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "2")
    replies.extend([CONFIG_OK, OK])
    await fc.refresh_public([entry], store, "available", 8)
    rec = store.get(entry.id)
    rec.heartbeat_at -= 90000
    rec.configured_at -= 90000
    await fc.refresh_public([entry], store, "available", 8)
    assert len(calls) == 2 and fc.active(entry, store)


@pytest.mark.asyncio
async def test_clients_agree_and_cannot_bypass(setup, monkeypatch):
    store, entry, replies, calls = setup
    replies.extend([CONFIG_OK, OK])
    await fc.refresh_public([entry], store, "available", 2)
    paid = ModelInfo("openrouter/paid", "openrouter", free_status="paid", capabilities=["chat"])
    monkeypatch.setattr(api.registry, "list_models", AsyncMock(return_value=[entry, paid]))
    monkeypatch.setattr(api, "check_app_budget", lambda *args: None)
    for prefix in ("AI_ADVENTURE", "AILINUX_WEBSITE"):
        key = "test-" + prefix
        monkeypatch.setenv(prefix+"_APP_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
        response = await api.get_client_models(None, None, key)
        assert response.models == response.verified_free_models == [entry.id]
        detail = response.model_details[0]
        assert detail["verified_capabilities"] == ["chat"]
        assert detail["capabilities"] == ["chat"]
        assert detail["reported_capabilities"] == ["chat", "tools", "vision"]
        assert response.free_categories["dialogue"] == response.free_categories["vision"] == [entry.id]
        assert detail["public_profile"]["source"] == "self_report"
        assert api.registry.model_catalog([entry])["free_categories"] == response.free_categories
        for fn in (api.client_chat, api.client_chat_stream):
            with pytest.raises(HTTPException) as exc:
                await fn(api.ChatRequest(model=paid.id, message="test"), authorization=None,
                         x_user_id=None, x_app_key=key)
            assert exc.value.status_code == 403
    entry.free_status = "paid"
    assert not fc.active(entry, store)


@pytest.mark.asyncio
async def test_two_google_sources_and_pagination(monkeypatch):
    monkeypatch.setattr(google, "_sources", {})
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "test1")
    monkeypatch.setenv("GEMINI_API_KEY", "test2")
    settings = SimpleNamespace(google_ai_studio_key="test1", gemini_api_key="test2")
    request = httpx.Request("GET", "https://example.test")
    client = AsyncMock()
    client.get.side_effect = [
        httpx.Response(200, request=request, json={"models":[{"name":"models/a"}],"nextPageToken":"p"}),
        httpx.Response(200, request=request, json={"models":[{"name":"models/b"}]}),
        httpx.Response(403, request=request),
    ]
    assert len(await google.discover_google(client, settings)) == 2
    assert client.get.await_args_list[1].kwargs["params"]["pageToken"] == "p"
    assert google.model_key("gemini/b") == "test1"
    client.get.side_effect = [httpx.Response(403, request=request),
        httpx.Response(200, request=request, json={"models":[{"name":"models/c"}]})]
    await google.discover_google(client, settings)
    assert google.model_key("c") == "test2"


@pytest.mark.asyncio
async def test_partial_budget_preserves_pending_configuration(setup):
    store, entry, replies, calls = setup
    replies.extend([CONFIG_OK, OK])
    await fc.refresh_public([entry, entry], store, "available", 1)
    assert not fc.active(entry, store)
    store = mc.CapabilityStore(store.path)
    await fc.refresh_public([entry, entry], store, "available", 1)
    assert calls == [fc.CONFIG, fc.HEARTBEAT]
    assert fc.active(entry, store)


def test_pinned_minicpm_options():
    assert mc.ollama_chat_options("openbmb/minicpm-v4.7:35b-a3b") == {"think": False}
    assert mc.ollama_chat_options("gemma4:12b") == {}


def test_nvidia_label_alone_never_confers_public_permission(monkeypatch):
    entry = ModelInfo("nvidia/vendor/new", "nvidia", capabilities=["chat"], free_endpoint=True)
    monkeypatch.delenv("NVIDIA_PUBLIC_FREE_ENABLED", raising=False)
    assert not fc.approved(entry)
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_ENABLED", "true")
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_MODEL_IDS", entry.id)
    assert fc.approved(entry)
    entry.free_status = "paid"
    assert not fc.approved(entry)


def test_hydrogen_requires_explicit_free_project(monkeypatch):
    mid = "gemini/gemini-4-hydrogen"
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "test")
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_MODEL_IDS", mid + ",gemini/gemini-4-neon")
    monkeypatch.delenv("TRIFORCE_GEMINI_FREE_CONFIRMED", raising=False)
    assert not fc.is_confirmed_free_gemini(mid)
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_CONFIRMED", "true")
    assert fc.is_confirmed_free_gemini(mid)
    assert not fc.is_confirmed_free_gemini("gemini/gemini-4-neon")


@pytest.mark.asyncio
async def test_wall_clock_slots_and_recovery(setup, monkeypatch):
    store, entry, replies, calls = setup
    clock = SimpleNamespace(now=12 * fc.HOUR + 3598)
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock.now))
    replies.extend([CONFIG_OK, OK, OK, OK, (503, ""), CONFIG_OK, OK])

    async def tick(candidates=False):
        await fc.refresh_public([entry], store, "available", 8, candidates=candidates)

    await tick()
    assert not calls
    await tick(True)
    profile = store.get(entry.id).public_profile
    assert fc.next_hour(clock.now) == 13 * fc.HOUR
    clock.now += 2
    await tick()
    store = mc.CapabilityStore(store.path)
    await tick(True)
    assert calls == [fc.CONFIG, fc.HEARTBEAT, fc.HEARTBEAT]
    assert store.get(entry.id).public_profile == profile
    clock.now += fc.HOUR
    await tick(True)
    assert calls[-1] == fc.HEARTBEAT and calls.count(fc.CONFIG) == 1
    clock.now += fc.HOUR
    await tick()
    assert not fc.active(entry, store)
    clock.now += fc.HOUR
    await tick(True)
    assert not fc.active(entry, store) and len(calls) == 5
    clock.now += fc.HOUR
    await tick()
    assert fc.active(entry, store) and calls[-2:] == [fc.CONFIG, fc.HEARTBEAT]


@pytest.mark.parametrize("answer", [
    '{"chat":true}', '{"capabilities":["chat","admin"],"tasks":[]}',
    '{"capabilities":["chat"],"tasks":["dialogue"],"price":0}',
    '{"capabilities":["vision"],"tasks":[]}', '{"capabilities":["chat"],"tasks":"coding"}',
    '{"capabilities":["chat"],"tasks":["unknown"]}', ' ' * 4097,
])
def test_untrusted_profile_is_not_a_permission(answer):
    assert fc.parse_profile(answer) is None


@pytest.mark.asyncio
async def test_hourly_loop_realigns_after_slow_work(monkeypatch):
    import asyncio
    from app.services import model_registry as mr
    clock = SimpleNamespace(now=3600 * 20 + 51)
    registry = mr.ModelRegistry()
    registry._cache = [object()]
    monkeypatch.setattr(registry, "_project_cache", lambda: None)
    monkeypatch.setattr(mr, "time", SimpleNamespace(time=lambda: clock.now))
    ticks = []

    async def probe(*args, candidates):
        ticks.append((clock.now, candidates))
        clock.now += 27
        return {}

    async def sleep(seconds):
        assert 0 < seconds <= fc.HOUR
        clock.now += seconds
        if len(ticks) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(fc, "refresh_public", probe)
    monkeypatch.setattr(mr.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await registry._heartbeat_loop()
    assert ticks == [(72051, True), (75600, False), (79200, True)]
