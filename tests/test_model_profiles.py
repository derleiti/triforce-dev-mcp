"""Model role profiles: validators, contract, failure classes, budget."""
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.routes import client_chat as c
from app.services import model_capabilities as mc
from app.services import model_profiles as mp
from app.services.model_registry import ModelInfo


def row(mid, provider, caps=("chat",), verified=("chat",), avail="ok"):
    return ModelInfo(id=mid, provider=provider, capabilities=list(caps),
                     availability=avail, verified_capabilities=list(verified))


# ── validators ───────────────────────────────────────────────────────────────
def test_dialogue_fast_pass_and_fails():
    assert mp.validate_dialogue_fast(
        "Stay behind me, friend. I smell smoke too.")["validator"] == "pass"
    assert mp.validate_dialogue_fast("x" * 900)["validator"] == "fail"
    assert mp.validate_dialogue_fast('{"reply": "hello"}')["validator"] == "fail"
    assert mp.validate_dialogue_fast(
        "As an AI language model, I cannot do that.")["validator"] == "fail"
    assert mp.validate_dialogue_fast("")["score"] == 0.0


def _dungeon(**over):
    data = {"title": "Hive", "quest_hook": "Find the crown",
            "boss_hook": "Queen waits",
            "rooms": [{"name": f"Room {i}", "description": "Dark.",
                       "enemy": "Rat", "loot_hook": "Old key"}
                      for i in range(3)]}
    data.update(over)
    return json.dumps(data)


def test_gamemaster_json_pass_and_schema_fails():
    ok = mp.validate_gamemaster_json(_dungeon())
    assert ok["validator"] == "pass" and ok["schema_valid"] is True
    assert mp.validate_gamemaster_json("not json")["validator"] == "fail"
    assert mp.validate_gamemaster_json(_dungeon(rooms=[]))["validator"] == "fail"
    bad = json.loads(_dungeon())
    bad["rooms"][0]["damage"] = 12
    verdict = mp.validate_gamemaster_json(json.dumps(bad))
    assert verdict["validator"] == "fail"
    assert "mechanic_numbers" in verdict["reasons"]


def test_status_thresholds():
    assert mp.status_for_score(0.91) == "recommended"
    assert mp.status_for_score(0.62) == "usable"
    assert mp.status_for_score(0.2) == "not_recommended"
    assert mp.status_for_score(None) == "not_checked"


def test_missing_profile_is_not_checked_never_recommended():
    profile = mp.normalize_profile(None, capabilities=["chat"])
    assert profile["profile_version"] == 1
    for role in mp.ROLES:
        assert profile["roles"][role]["status"] == "not_checked"
        assert profile["roles"][role]["score"] is None
    ocr = mp.normalize_profile({}, capabilities=["ocr"])
    assert ocr["roles"]["dialogue_fast"]["status"] == "not_applicable"


def test_quota_failure_keeps_passed_role_check():
    now = time.time()
    profile = mp.record_role_result(
        None, "dialogue_fast", score=0.95, validator="pass",
        http_status=200, latency_ms=800, failure_class=None, now=now)
    assert profile["roles"]["dialogue_fast"]["status"] == "recommended"
    profile = mp.record_role_result(
        profile, "dialogue_fast", score=None, validator="fail",
        http_status=None, latency_ms=50, failure_class="quota_exceeded",
        now=now + 60)
    entry = profile["roles"]["dialogue_fast"]
    assert entry["status"] == "recommended" and entry["score"] == 0.95
    assert entry["failure_class"] == "quota_exceeded"
    assert profile["evidence"][-1]["failure_class"] == "quota_exceeded"
    # A real capability fail does overwrite.
    profile = mp.record_role_result(
        profile, "dialogue_fast", score=0.1, validator="fail",
        http_status=200, latency_ms=50, failure_class="schema_invalid",
        now=now + 120)
    assert profile["roles"]["dialogue_fast"]["status"] == "not_recommended"


def test_stale_evidence():
    old = time.time() - mp.PROFILE_TTL_SECONDS - 10
    profile = mp.record_role_result(
        None, "dialogue_fast", score=0.95, validator="pass",
        http_status=200, latency_ms=1, failure_class=None, now=old)
    fresh = mp.normalize_profile(profile, capabilities=["chat"])
    assert fresh["roles"]["dialogue_fast"]["status"] == "stale"


def test_failure_class_mapping_incl_exhausted_400():
    assert mp.failure_class_for("quota_exceeded") == "quota_exceeded"
    assert mp.failure_class_for("rate_limited") == "rate_limited"
    assert mp.failure_class_for("unauthorised") == "auth_failed"
    assert mp.failure_class_for("not_found") == "model_not_found"
    state, _ = mc.classify_http_status(400, "credit balance is too low")
    assert state == mc.AVAIL_QUOTA


# ── store migration ──────────────────────────────────────────────────────────
def test_store_migrates_old_records(tmp_path):
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps({"version": 0, "models": {
        "mistral/x": {"model_id": "mistral/x", "provider": "mistral",
                      "capabilities": ["chat"], "availability": "ok"}}}))
    store = mc.CapabilityStore(path)
    record = store.get("mistral/x")
    assert record is not None and record.profile == {}
    profile = mp.normalize_profile(record.profile, capabilities=["chat"])
    assert profile["roles"]["gamemaster_json"]["status"] == "not_checked"


# ── endpoint contract ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_models_endpoint_profile_fields_and_old_fields(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic")
    rows = [row("mistral/mistral-medium-latest", "mistral"),
            row("mistral/mistral-ocr-latest", "mistral",
                caps=("ocr",), verified=("ocr",))]
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=rows))
    record = mc.CapabilityRecord(model_id="mistral/mistral-medium-latest",
                                 provider="mistral", capabilities=["chat"],
                                 availability="ok", probed_at=time.time(),
                                 verified_at={"chat": time.time()})
    record.profile = mp.record_role_result(
        None, "dialogue_fast", score=0.9, validator="pass", http_status=200,
        latency_ms=700, failure_class=None)
    store = type("S", (), {"get": lambda self, m: record
                           if m == record.model_id else None})()
    monkeypatch.setattr(mc, "get_store", lambda: store)
    monkeypatch.setattr(c, "user_has_copa_entitlement", lambda u: True)
    monkeypatch.setenv("AI_ADVENTURE_APP_KEY_SHA256",
                       hashlib.sha256(b"app-secret").hexdigest())
    with pytest.raises(HTTPException) as exc:
        await c.get_client_models(authorization=None, x_user_id=None, x_app_key=None)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        await c.get_client_models(authorization=None, x_user_id=None, x_app_key="wrong")
    assert exc.value.status_code == 401
    app = await c.get_client_models(authorization=None, x_user_id=None,
                                    x_app_key="app-secret")
    detail = app.model_details[0]
    for field in ("curated", "availability", "verified_capabilities",
                  "eligible_for_tier", "active", "roles"):
        assert field in detail
    assert detail["profile_version"] == 1
    roles = detail["profile"]["roles"]
    assert roles["dialogue_fast"]["status"] == "recommended"
    assert roles["gamemaster_json"]["status"] == "not_checked"
    assert roles["companion_decision"]["status"] == "not_checked"
    assert "_checked_ts" not in roles["dialogue_fast"]
    assert detail["profile"]["recommended_params"]["dialogue_fast"]["max_tokens"] == 220


# ── role rotation budget + curated-only ──────────────────────────────────────
@pytest.mark.asyncio
async def test_role_rotation_budget_and_curated_only(monkeypatch, tmp_path):
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "mistral,openrouter")
    monkeypatch.setenv("CAPABILITY_ROLE_PROBE_LIMIT", "2")
    monkeypatch.setattr(mc, "fetch_declared_maps", AsyncMock(return_value={}))
    calls = []

    async def fake_probe(self, model_id, provider):
        result = mc.ProbeResult()
        result.attempted = True
        result.availability = mc.AVAIL_OK
        result.capabilities = {mc.CHAT}
        return result

    async def fake_role(self, model_id, provider, role):
        calls.append((model_id, role))
        return {"score": 0.9, "validator": "pass", "http_status": 200,
                "latency_ms": 500, "failure_class": None}

    monkeypatch.setattr(mc.ModelProber, "probe", fake_probe)
    monkeypatch.setattr(mc.ModelProber, "probe_role", fake_role)
    store = mc.CapabilityStore(tmp_path / "capabilities.json")
    models = [SimpleNamespace(id=f"mistral/m{i}", provider="mistral",
                              capabilities=["chat"]) for i in range(5)]
    models.append(SimpleNamespace(id="openrouter/vendor/paid",
                                  provider="openrouter", capabilities=["chat"]))
    stats = await mc.refresh_capabilities(
        models, store, mode=mc.MODE_AVAILABLE, probe_limit=96, force=True)
    assert stats["role_probed"] == 2
    assert len(calls) == 2
    assert all(not mid.startswith("openrouter/") for mid, _ in calls)
    profiled = [r for r in store.all() if r.profile]
    assert len(profiled) == 2
    assert profiled[0].profile["roles"]["dialogue_fast"]["status"] == "recommended"
