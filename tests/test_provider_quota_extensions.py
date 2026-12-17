import asyncio

import httpx
import pytest

from app.services import model_capabilities as mc, provider_chat
from app.services.extra_providers import BASES, KEYS
from app.services.model_registry import ModelInfo, ModelRegistry


@pytest.mark.parametrize("provider", BASES)
async def test_optional_chat(monkeypatch, provider):
    registry = ModelRegistry()
    monkeypatch.delenv(KEYS[provider], raising=False)
    assert await registry._discover_extra(provider) == []
    monkeypatch.setenv(KEYS[provider], "fake")
    model = "glm-4.7-flash" if provider == "zai" else "vendor/chat"

    async def get(client, url, headers):
        assert url == BASES[provider] + "/models"
        assert headers["Authorization"] == "Bearer fake"
        return httpx.Response(200, request=httpx.Request("GET", url),
                              json={"data": [None, {}, {"id": model, "metadata": {"tags": ["chat"]},
                                                        "endpoints": ["chat/completions"]}]})

    async def post(name, url, headers, payload, timeout):
        assert name == provider and url == BASES[name] + "/chat/completions"
        assert payload["model"] == model
        return {"choices": [{"message": {"content": "OK"}}]}

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(provider_chat, "_post", post)
    entry, = await registry._discover_extra(provider)
    assert (entry.free_status == "catalog_free") == (provider == "zai")
    assert not mc.confirmed_free_probe(entry)
    assert mc.probe_config(provider, entry.id)["base"] == BASES[provider]
    result = await provider_chat.chat_completion(entry, entry.id, [{"role": "user", "content": "hi"}])
    assert "OK" in str(result)

    async def stream(name, url, headers, payload, *args):
        assert name == provider and url == BASES[name] + "/chat/completions"
        assert payload["model"] == model
        yield "delta"

    monkeypatch.setattr(provider_chat, "_stream_sse_request", stream)
    assert [s async for s in provider_chat.stream_completion(entry, entry.id, [])] == ["delta"]


async def test_budget_filter_and_timeout(monkeypatch, tmp_path):
    store = mc.CapabilityStore(tmp_path / "store.json")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "1")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "groq,mistral,nvidia")
    monkeypatch.setattr(mc, "PROBE_CYCLE_TIMEOUT", .05)
    assert store.reserve_probe("groq", 1)
    called = []

    async def probe(self, mid, provider):
        called.append(provider)
        if provider == "nvidia":
            await asyncio.sleep(10)
        result = mc.ProbeResult()
        result.attempted = True
        result.availability = mc.AVAIL_OK
        result.capabilities.add("chat")
        return result

    monkeypatch.setattr(mc.ModelProber, "probe", probe)
    models = [ModelInfo(p + "/mini", p, ["chat"]) for p in ("groq", "mistral", "nvidia")]
    stats = await mc.refresh_capabilities(models, store, mode="available", probe_limit=2, refresh_metadata=False)
    assert stats["budget_skipped"] == {"groq": 1}
    assert sorted(called) == ["mistral", "nvidia"]
    assert stats["timed_out"] == stats["probed"] == 1
    assert store.get("mistral/mini").availability == "ok"
    assert store.get("nvidia/mini").availability == "unknown"


def test_quota_scope():
    assert not mc.account_failure(429, mc.AVAIL_QUOTA, "per-model quota_exceeded")
    assert mc.account_failure(429, mc.AVAIL_QUOTA, "insufficient_quota")
    assert mc.account_failure(402, mc.AVAIL_QUOTA, "")


@pytest.mark.parametrize("provider", BASES)
async def test_auth_failure_and_opt_in(monkeypatch, provider):
    monkeypatch.setenv(KEYS[provider], "fake")
    monkeypatch.delenv("CAPABILITY_AVAILABLE_PROVIDERS", raising=False)
    assert provider not in mc.available_probe_providers()

    async def unauthorized(client, url, headers):
        return httpx.Response(401, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", unauthorized)
    registry = ModelRegistry()
    assert await registry._discover_extra(provider) == []
    assert registry._provider_status[provider]["status"] == "invalid_credentials"


async def test_exhausted_total_no_http(tmp_path, monkeypatch):
    store = mc.CapabilityStore(tmp_path / "store.json")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_TOTAL_DAILY_LIMIT", "1")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "groq")
    assert store.reserve_probe("mistral", 1)
    stats = await mc.refresh_capabilities([ModelInfo("groq/m", "groq", ["chat"])],
                                          store, mode="available", refresh_metadata=False)
    assert stats["scheduled"] == 0
    assert stats["budget_skipped"] == {"groq": 1}
