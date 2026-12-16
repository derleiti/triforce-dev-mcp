"""Curated HTTP-200 list, AI Adventure app key, CopaOCR entitlement."""
import hashlib
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.routes import client_chat as c
from app.services.model_registry import ModelInfo
from app.services import model_capabilities as mc


def row(mid, provider, caps=("chat",), verified=("chat",), avail="ok"):
    return ModelInfo(id=mid, provider=provider, capabilities=list(caps),
                     availability=avail, verified_capabilities=list(verified))


def test_curated_only_http200_verified(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setattr(mc, "get_store", lambda: type("S", (), {"get": lambda self, m: None})())
    rows = [
        row("mistral/mistral-medium-latest", "mistral"),
        row("mistral/unknown", "mistral", verified=(), avail="unknown"),
        row("openrouter/vendor/paid", "openrouter"),
        row("openrouter/vendor/free:free", "openrouter"),
        row("mistral/mistral-ocr-latest", "mistral", caps=("ocr",), verified=("ocr",)),
    ]
    assert c.curated_model_ids(rows) == [
        "mistral/mistral-medium-latest", "openrouter/vendor/free:free"]
    assert c.curated_model_ids(rows, "ocr") == ["mistral/mistral-ocr-latest"]


def test_app_key_hash(monkeypatch):
    monkeypatch.setenv("AI_ADVENTURE_APP_KEY_SHA256",
                       hashlib.sha256(b"app-secret").hexdigest())
    monkeypatch.delenv("AI_ADVENTURE_APP_KEY", raising=False)
    assert c.is_ai_adventure_app_key("app-secret")
    assert not c.is_ai_adventure_app_key("wrong")
    with pytest.raises(HTTPException) as exc:
        c.resolve_caller(None, None, "wrong")
    assert exc.value.status_code == 401
    assert c.resolve_caller(None, None, "app-secret")[2] is True


@pytest.mark.asyncio
async def test_models_endpoint_curated_and_copa(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic")
    rows = [row("mistral/mistral-medium-latest", "mistral"),
            row("mistral/unknown", "mistral", verified=(), avail="unknown"),
            row("mistral/mistral-ocr-latest", "mistral", caps=("ocr",), verified=("ocr",))]
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(mc, "get_store", lambda: type("S", (), {"get": lambda self, m: None})())
    monkeypatch.setattr(c, "user_has_copa_entitlement", lambda u: u == "copa@example.test")
    with pytest.raises(HTTPException) as exc:
        await c.get_client_models(authorization=None, x_user_id=None, x_app_key=None)
    assert exc.value.status_code == 401
    assert exc.value.detail["error"] == "authentication_required"
    monkeypatch.setenv("AI_ADVENTURE_APP_KEY_SHA256",
                       hashlib.sha256(b"app-secret").hexdigest())
    app = await c.get_client_models(authorization=None, x_user_id=None,
                                    x_app_key="app-secret")
    assert app.models == ["mistral/mistral-medium-latest"]
    assert app.backend == "curated" and app.curated is True
    assert app.tier == "app" and app.app_id == "ai-adventure"
    monkeypatch.setattr(c, "get_user_and_tier_from_headers",
                        lambda *a: ("copa@example.test", c.UserTier.REGISTERED))
    copa = await c.get_client_models(authorization="Bearer x", x_user_id=None, x_app_key=None)
    assert "mistral/mistral-ocr-latest" in copa.models


@pytest.mark.asyncio
async def test_chat_rejects_anonymous_and_non_curated(monkeypatch):
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=[]))
    with pytest.raises(HTTPException) as exc:
        await c.client_chat(c.ChatRequest(model="mistral/unknown", message="hi"),
                            authorization=None, x_user_id=None, x_client_id=None,
                            x_aicoder_keepalive="", x_app_key=None)
    assert exc.value.status_code == 401
    assert exc.value.detail["error"] == "authentication_required"
    monkeypatch.setenv("AI_ADVENTURE_APP_KEY_SHA256",
                       hashlib.sha256(b"app-secret").hexdigest())
    with pytest.raises(HTTPException) as exc:
        await c.client_chat(c.ChatRequest(model="mistral/unknown", message="hi"),
                            authorization=None, x_user_id=None, x_client_id=None,
                            x_aicoder_keepalive="", x_app_key="app-secret")
    assert exc.value.status_code == 403
    assert exc.value.detail["error"] == "model_not_curated"


@pytest.mark.asyncio
async def test_copa_ocr_probe_has_priority(monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setenv("CAPABILITY_AVAILABLE_PROVIDERS", "mistral")
    monkeypatch.setattr(mc, "fetch_declared_maps", AsyncMock(return_value={}))
    probed = []

    async def fake_probe(self, model_id, provider):
        probed.append(model_id)
        result = mc.ProbeResult()
        result.attempted = True
        result.availability = mc.AVAIL_OK
        result.capabilities = {mc.OCR if model_id.endswith("ocr-latest") else mc.CHAT}
        return result

    monkeypatch.setattr(mc.ModelProber, "probe", fake_probe)
    store = mc.CapabilityStore(tmp_path / "capabilities.json")
    models = [
        SimpleNamespace(id="mistral/ministral-3b-latest", provider="mistral",
                        capabilities=["chat"]),
        SimpleNamespace(id="mistral/mistral-small-latest", provider="mistral",
                        capabilities=["chat"]),
        SimpleNamespace(id="mistral/mistral-ocr-latest", provider="mistral",
                        capabilities=["ocr", "vision"]),
    ]
    stats = await mc.refresh_capabilities(
        models, store, mode=mc.MODE_AVAILABLE, probe_limit=1, force=True)
    assert stats["probed"] == 1
    assert probed == ["mistral/mistral-ocr-latest"]
    assert mc.OCR in store.get("mistral/mistral-ocr-latest").verified_at


def test_website_app_key_scoped_and_separate_budget(monkeypatch):
    monkeypatch.setenv("AI_ADVENTURE_APP_KEY_SHA256",
                       hashlib.sha256(b"adventure-secret").hexdigest())
    monkeypatch.setenv("AILINUX_WEBSITE_APP_KEY_SHA256",
                       hashlib.sha256(b"website-secret").hexdigest())
    monkeypatch.delenv("AI_ADVENTURE_APP_KEY", raising=False)
    monkeypatch.delenv("AILINUX_WEBSITE_APP_KEY", raising=False)
    assert c.resolve_app_key("website-secret") == "ailinux-website"
    assert c.resolve_app_key("adventure-secret") == "ai-adventure"
    assert c.resolve_app_key("wrong") is None
    user_id, tier, is_app = c.resolve_caller(None, None, "website-secret")
    assert (user_id, is_app) == ("app:ailinux-website", True)
    # Website key must not unlock CopaOCR entitlement.
    assert not c.user_has_copa_entitlement(user_id)
    # Budgets are per app: exhausting website does not block adventure.
    monkeypatch.setenv("AILINUX_WEBSITE_DAILY_TOKEN_LIMIT", "10")
    c._app_usage.clear()
    c.track_app_tokens(10, "ailinux-website")
    with pytest.raises(HTTPException) as exc:
        c.check_app_budget("ailinux-website")
    assert exc.value.status_code == 429
    c.check_app_budget("ai-adventure")  # separate budget, no raise
    c._app_usage.clear()


@pytest.mark.asyncio
async def test_models_endpoint_website_key(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic")
    monkeypatch.setenv("AILINUX_WEBSITE_APP_KEY_SHA256",
                       hashlib.sha256(b"website-secret").hexdigest())
    monkeypatch.delenv("AILINUX_WEBSITE_APP_KEY", raising=False)
    rows = [row("mistral/mistral-medium-latest", "mistral"),
            row("mistral/mistral-ocr-latest", "mistral", caps=("ocr",), verified=("ocr",))]
    monkeypatch.setattr(c.registry, "list_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(mc, "get_store", lambda: type("S", (), {"get": lambda self, m: None})())
    resp = await c.get_client_models(authorization=None, x_user_id=None,
                                     x_app_key="website-secret")
    assert resp.app_id == "ailinux-website"
    assert resp.tier_name == "AILinux Website"
    assert resp.models == ["mistral/mistral-medium-latest"]  # no OCR entitlement
    with pytest.raises(HTTPException) as exc:
        await c.get_client_models(authorization=None, x_user_id=None, x_app_key=None)
    assert exc.value.status_code == 401


def test_wordpress_proxy_sends_website_key_server_side():
    php = open("docker/wordpress/html/wp-content/plugins/nova-ai-frontend/"
               "nova-ai-frontend.php").read()
    assert "X-AILinux-App-Key" in php
    assert "NOVA_AI_WEBSITE_APP_KEY" in php
    js = open("docker/wordpress/html/wp-content/plugins/nova-ai-frontend/"
              "assets/nova-ai.js").read()
    assert "models unavailable" in js
    assert "website-secret" not in php and "website-secret" not in js
