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


@pytest.mark.parametrize("mid,cap", [
    ("openrouter/scaledown/toolcall:free", "tools_only"),
    ("openrouter/scaledown/toolcall-fast:free", "tools_only"),
    ("cloudflare/@cf/cloudflare/clef-2", "decision"),
    ("cloudflare/@cf/cloudflare/clairic", "field_extraction"),
    ("cloudflare/@cf/meta/llama-guard-3-8b", "moderation"),
    ("gemini/gemini-3.8-flash-tts", "audio"),
    ("gemini/gemini-3-pro-image-preview", "image_gen"),
])
def test_contract_overrides_stale_chat(setup, mid, cap):
    import time
    from app.services.model_registry import ModelRegistry
    store = setup[0]
    entry = ModelInfo(mid, mid.split("/")[0], capabilities=["chat"], free_status="catalog_free")
    store.put(mc.CapabilityRecord(mid, entry.provider, verified_at={"chat": time.time()}))
    registry = ModelRegistry()
    registry._discovery_cache = [entry]
    registry._project_cache()
    row = registry._cache[0]
    assert row.capabilities == [cap] and not row.verified_capabilities
    assert not mc.probeable_capabilities(row.capabilities)
    assert not fc.approved(entry)


@pytest.mark.parametrize("code,error,reason", [
    (400, "unsupported parameter private", "unsupported_parameter"),
    (400, "billing settings", "request_rejected"),
    (401, "", "authentication_failed"),
    (402, "", "payment_required"),
    (403, "API_KEY_SERVICE_BLOCKED", "service_blocked"),
    (403, "gated", "permission_denied"),
    (404, "", "route_or_model_missing"),
    (410, "", "retired"),
    (422, "field required", "invalid_schema"),
    (429, "billing page", "rate_limited"),
    (429, "insufficient_quota", "quota_exhausted"),
    (503, "", "provider_error"),
])
def test_safe_reasons(code, error, reason):
    state, detail = mc.classify_http_status(code, error + " SECRET")
    assert "SECRET" not in detail
    check = fc.check_result(fc.CONFIG, None, state, detail, False)
    assert check["reason"] == reason and check["http_status"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,reason", [
    ({"message": {"content": "OK"}, "finish_reason": "length"}, "output_limit"),
    ({"message": {"reasoning_content": "SECRET"}}, "reasoning_only"),
    ({"message": {"content": ""}}, "empty_output"),
    ({"message": {"refusal": "SECRET"}}, "blocked_output"),
    ({"message": {"content": "OK"}, "error": {"code": 429}}, "embedded_error"),
    ({"message": {"content": "wrong"}}, "invalid_heartbeat"),
])
async def test_bad_heartbeat_reasons(setup, monkeypatch, choice, reason):
    store, entry, _, _ = setup
    responses = [{"choices": [{"message": {"content": CONFIG_OK[1]}}]}, {"choices": [choice]}]

    async def post(*args, **kwargs):
        return httpx.Response(200, json=responses.pop(0))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await fc.refresh_public([entry], store, "available", 8)
    check = mc.CapabilityStore(store.path).get(entry.id).public_check
    assert check["stage"] == "heartbeat" and check["reason"] == reason
    assert check["http_status"] == 200 and not fc.active(entry, store)
    assert "SECRET" not in store.path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,compact", [
    ("nvidia/nemotron-3-ultra-550b-a55b", True),
    ("nvidia/nemotron-3.5-lightning-30b-a3b", True),
    ("stepfun-ai/step-5-preview", False),
])
async def test_nim_probe_parameters(setup, monkeypatch, name, compact):
    store = setup[0]
    entry = ModelInfo("nvidia/" + name, "nvidia", capabilities=["chat"], free_endpoint=True)
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "nvidia")
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_ENABLED", "true")
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_MODEL_IDS", entry.id)
    monkeypatch.setattr(mc, "probe_config", lambda *a: dict(style="openai", key="test", base="https://example.invalid", env=""))
    calls = []

    async def post(self, url, json, **kwargs):
        calls.append(json)
        return httpx.Response(200, json={"choices": [{"message": {"content": CONFIG_OK[1] if len(calls) == 1 else "OK"}}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await fc.refresh_public([entry], store, "available", 8)
    assert len(calls) == 2 and fc.active(entry, store)
    for i, body in enumerate(calls):
        assert body.get("chat_template_kwargs") == ({"enable_thinking": False} if compact else None)
        assert ("response_format" in body) == (compact and i == 0)


def test_read_only_operator_report(setup):
    store = setup[0]
    for i, detail in enumerate(("HTTP 402 SECRET", "HTTP 429 SECRET", "empty text output SECRET")):
        store.put(mc.CapabilityRecord(str(i), "test", probed_at=1, availability_detail=detail))
    rows = list(fc.operator_report(store))
    assert [r["reason"] for r in rows] == ["payment_required", "limit_unspecified", "empty_output"]
    assert "SECRET" not in str(rows) and not store.path.exists()


@pytest.mark.asyncio
async def test_stale_private_record_cannot_trigger_chat(setup):
    store = setup[0]
    mid = "openrouter/scaledown/toolcall:free"
    entry = ModelInfo(mid, "openrouter", capabilities=["chat"], free_status="catalog_free")
    store.put(mc.CapabilityRecord(mid, "openrouter", capabilities=["chat"], source="probed"))
    stats = await mc.refresh_capabilities([entry], store, mode="available", force=True, refresh_metadata=False)
    assert stats["skipped_probe"] == 1 and not setup[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,reason", [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "blocked_output"),
    ({"candidates": [{"finishReason": "MAX_TOKENS"}]}, "output_limit"),
    ({"candidates": [{"content": {"parts": [{"thought": True, "text": "OK"}]}}]}, "reasoning_only"),
    ({"error": {"code": 200}}, "embedded_error"),
    ({"error": {"code": 429}}, "rate_limited"),
    ([], "invalid_response"),
])
async def test_native_response_errors(setup, reply, reason):
    cfg = dict(style="gemini", base="https://example.invalid", key="test", env="")
    client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json=reply)))
    body = {"messages": [{"content": fc.HEARTBEAT}], "max_tokens": 8}
    data, state, detail = await mc.ModelProber(store=setup[0], mode="available")._request(
        client, "gemini", cfg, "test", "/chat/completions", body)
    check = fc.check_result(fc.HEARTBEAT, data, state, detail, False)
    assert check["reason"] == reason and check["http_status"] == 200


@pytest.mark.asyncio
async def test_old_failure_gets_a_turn_even_with_single_slot(setup, monkeypatch):
    from dataclasses import replace
    store, active, replies, calls = setup
    retry = replace(active, id="openrouter/zzz:free")
    clock = SimpleNamespace(now=13 * fc.HOUR)
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock.now))
    replies.extend([(503, ""), CONFIG_OK, OK, CONFIG_OK, OK, OK])
    await fc.refresh_public([retry], store, "available", 1)
    clock.now += fc.HOUR
    await fc.refresh_public([active], store, "available", 2)
    for _ in range(3):
        clock.now += fc.HOUR
        store = mc.CapabilityStore(store.path)
        await fc.refresh_public([active, retry], store, "available", 1, candidates=False)
    assert calls == [fc.CONFIG, fc.CONFIG, fc.HEARTBEAT, fc.CONFIG, fc.HEARTBEAT, fc.HEARTBEAT]
    assert fc.active(retry, store) and fc.active(active, store)
    assert store.get(active.id).heartbeat_at == clock.now


@pytest.mark.asyncio
async def test_pending_profile_survives_daily_reset(setup, monkeypatch):
    store, entry, replies, calls = setup
    replies.extend([CONFIG_OK, OK])
    clock = SimpleNamespace(now=10 * fc.HOUR)
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock.now))
    await fc.refresh_public([entry], store, "available", 1)
    clock.now += 15 * fc.HOUR
    store = mc.CapabilityStore(store.path)
    await fc.refresh_public([entry], store, "available", 1, candidates=False)
    assert calls == [fc.CONFIG, fc.HEARTBEAT] and fc.active(entry, store)


@pytest.mark.asyncio
async def test_full_provider_budget_leaves_sweep_slot_for_next(setup, monkeypatch):
    store, entry, replies, calls = setup
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "nvidia,openrouter")
    monkeypatch.setenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "1")
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_ENABLED", "true")
    n = ModelInfo("nvidia/vendor/m", "nvidia", capabilities=["chat"], free_endpoint=True)
    monkeypatch.setenv("NVIDIA_PUBLIC_FREE_MODEL_IDS", n.id)
    monkeypatch.setattr(mc, "probe_config", lambda *a: dict(style="openai", key="test", base="https://example.invalid", env=""))
    assert store.reserve_probe("nvidia", 1)
    replies.append(CONFIG_OK)
    stats = await fc.refresh_public([n, entry], store, "available", 1)
    assert stats["budget_blocked"] == 1 and stats["requests"] == 1
    assert calls == [fc.CONFIG] and store.get(n.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model,expected", [
    ("mistral", "mistral-large-4", {"reasoning_effort": "low"}),
    ("mistral", "mistral-large-latest", {"reasoning_effort": "low"}),
    ("mistral", "zai-glm-5-3-flash", {"reasoning_effort": "low"}),
    ("mistral", "mistral-small-latest", {}),
    ("mistral", "zai-glm-5-4", {}),
    ("nvidia", "nvidia/nemotron-3.5-bolt-e4b", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("openai-compatible", "mistral-large-4", {}),
])
async def test_provider_specific_probe_controls(setup, provider, model, expected):
    cfg = dict(style="openai", base="https://example.invalid", key="test", env="")
    client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json={})))
    body = {"messages": [{"content": fc.HEARTBEAT}], "max_tokens": 128}
    await mc.ModelProber(store=setup[0], mode="available")._request(
        client, provider, cfg, model, "/chat/completions", dict(body))
    assert client.post.await_args.kwargs["json"] == {**body, **expected}


def test_mistral_thinking_is_never_an_answer():
    parts = [{"type": "thinking", "thinking": [{"text": "OK"}]}]
    msg = {"content": parts}
    assert not mc._message_text(msg)
    assert fc.check_result(fc.HEARTBEAT, {"choices": [{"message": msg}]}, mc.AVAIL_OK, "", False)["reason"] == "reasoning_only"
    parts.append({"type": "text", "text": "visible"})
    assert mc._message_text(msg) == "visible"


@pytest.mark.asyncio
async def test_two_days_paced_under_realistic_load(setup, monkeypatch):
    from dataclasses import replace
    import time
    store, entry, replies, calls = setup
    entries = [replace(entry, id=f"openrouter/m{i}:free") for i in range(11)]
    monkeypatch.setenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "48")
    clock = SimpleNamespace(now=20000 * 86400)
    gmtime = time.gmtime
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(mc.time, "gmtime", lambda: gmtime(clock.now))
    replies.extend([CONFIG_OK, OK] * 11 + [OK] * 74)
    hourly = []
    for hour in range(48):
        before = len(calls)
        await fc.refresh_public(entries, store, "available", 96, candidates=hour % 2 == 0)
        hourly.append(len(calls) - before)
        if hour in (5, 23, 35):
            store = mc.CapabilityStore(store.path)
        assert all(fc.active(m, store) for m in entries)
        clock.now += fc.HOUR
    assert min(hourly) >= 1 and sum(hourly[:24]) == 48
    assert hourly[24:] == [2] * 24 and not replies
    assert all(clock.now - store.get(m.id).heartbeat_at <= 6 * fc.HOUR for m in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,next_limit", [("length", 512), ("stop", 128)])
async def test_reasoning_limit_recovery_is_scheduled_and_persistent(setup, monkeypatch, finish, next_limit):
    store, entry, _, _ = setup
    entry.capabilities.append("reasoning")
    limits = []
    replies = [(CONFIG_OK[1], "stop"), ("", finish), (CONFIG_OK[1], "stop"), ("OK", "stop")]

    async def post(self, url, json, **kwargs):
        limits.append(json["max_tokens"])
        answer, end = replies.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}, "finish_reason": end}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await fc.refresh_public([entry], store, "available", 8)
    await fc.refresh_public([entry], store, "available", 8)
    assert limits == [1024, 128] and not fc.active(entry, store)
    store.get(entry.id).heartbeat_at -= 7201
    await fc.refresh_public([entry], store, "available", 1)
    store = mc.CapabilityStore(store.path)
    await fc.refresh_public([entry], store, "available", 1)
    assert limits == [1024, 128, 1024, next_limit] and fc.active(entry, store)
