"""
AILinux Client Chat API
Tier-basierter Chat:
- Guest: verifizierte Ollama-Modelle
- Registered: Ollama + konfigurierte Free-Quota-Provider
- Pro/Enterprise: alle konfigurierten Chat-Provider
"""
from fastapi import APIRouter, HTTPException, Header, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Any, Optional, List
import asyncio
import hashlib
import hmac
import json
import httpx
import os
import logging
import time
from datetime import datetime

from ..services.user_tiers import (
    tier_service, UserTier, FREE_MODELS_OLLAMA, LOCAL_FALLBACK_MODEL,
    LOCAL_OLLAMA_MODELS
)
from ..services.model_registry import OPENROUTER_FREE_ROUTER, registry
from ..services.provider_chat import chat_completion, normalize_tools, stream_completion
from ..services.model_availability import availability_service
from ..services.nvidia_public_access import is_public_free_nvidia_model
from ..mcp.agent_instructions import merge_system_policy

logger = logging.getLogger("ailinux.client_chat")

router = APIRouter(prefix="/client", tags=["Client Chat"])

# Backend Config
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# JWT Config - Import from auth module to share secret
from .client_auth import decode_authorization_header, require_admin




def extract_user_and_tier_from_token(authorization: str = None) -> tuple:
    """Return (user, tier) for a verified bearer token.

    Missing auth is still allowed for guest endpoints. Once an Authorization
    header is supplied, however, it must be valid; malformed/expired bearer
    tokens must never silently downgrade to an anonymous guest session.
    """
    if not authorization:
        return None, None

    payload = decode_authorization_header(authorization)
    email = payload.get("email") or payload.get("sub")
    tier = payload.get("tier") or payload.get("role")
    if email:
        logger.debug("Token valid: email=%s, tier=%s", email, tier)
    return email, tier


def get_user_and_tier_from_headers(
    authorization: str = None,
    x_user_id: str = None
) -> tuple:
    """
    Ermittelt User-ID und Tier aus Headers.
    
    Priorität:
    1. JWT Token (enthält beides - kein Lookup)
    2. X-User-ID + tier_service Lookup  
    3. "anonymous" + GUEST
    
    Returns: (user_id, UserTier)
    """
    # 1. JWT Token - Tier direkt aus Token
    if authorization:
        email, tier_str = extract_user_and_tier_from_token(authorization)
        if email:
            try:
                tier = UserTier(tier_str) if tier_str else tier_service.get_user_tier(email)
            except ValueError:
                tier = tier_service.get_user_tier(email)
            return email, tier
    
    # X-User-ID is untrusted caller metadata, not authentication. Without a
    # verified bearer JWT the caller is always a guest; otherwise an attacker
    # could impersonate a known Pro/Enterprise user by sending only this header.
    return "anonymous", UserTier.GUEST


# Legacy wrapper for compatibility
def extract_user_from_token(authorization: str = None) -> Optional[str]:
    """Legacy wrapper - use extract_user_and_tier_from_token instead."""
    email, _ = extract_user_and_tier_from_token(authorization)
    return email


def get_user_id_from_headers(authorization: str = None, x_user_id: str = None) -> str:
    """Legacy wrapper - use get_user_and_tier_from_headers instead."""
    user_id, _ = get_user_and_tier_from_headers(authorization, x_user_id)
    return user_id




class ChatMessage(BaseModel):
    role: str
    # String for normal chat, OpenAI-style content blocks for multimodal turns.
    content: Any
    # Preserve the OpenAI-compatible native tool-call loop across the AICoder ->
    # TriForce -> provider boundary. These fields are required on continuation
    # turns after an assistant requested a tool.
    tool_calls: Optional[List[dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class ChatRequest(BaseModel):
    message: Optional[str] = None
    messages: Optional[List[ChatMessage]] = None
    model: Optional[str] = None
    system_prompt: Optional[str] = None
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = 4096
    tools: Optional[List[dict[str, Any]]] = None
    tool_choice: Any = "auto"


class ChatResponse(BaseModel):
    response: str
    model: str
    tier: str
    backend: str  # "ollama" oder Provider-ID
    tool_calls: List[dict[str, Any]] = Field(default_factory=list)
    tokens_used: Optional[int] = None  # None bei Ollama für Pro (unlimited)
    tokens_unlimited: Optional[bool] = False  # True wenn Ollama für Pro/Enterprise
    latency_ms: Optional[int] = None
    fallback_used: Optional[bool] = False  # True wenn lokales Fallback-Modell verwendet wurde
    tool_transport: str = "none"  # none | native | text_fallback
    finish_reason: Optional[str] = None
    provider_diagnostics: dict[str, Any] = Field(default_factory=dict)


class ModelsResponse(BaseModel):
    tier: str
    tier_name: str
    model_count: int
    models: List[str]
    model_details: List[dict[str, Any]] = Field(default_factory=list)
    active_models: List[str] = Field(default_factory=list)
    verified_free_models: List[str] = Field(default_factory=list)
    backend: str
    upgrade_available: bool
    curated: bool = True
    app_id: Optional[str] = None


SUPPORTED_CHAT_PROVIDERS = {
    "ollama", "openai", "anthropic", "gemini", "mistral", "groq",
    "cerebras", "nvidia", "cohere", "openrouter", "together", "fireworks",
    "cloudflare", "huggingface", "github", "kimi",
}

PROVIDER_KEY_ENVS = {
    "openai": ("OPENAI_API_KEY", "OPENROUTER_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": (
        "GEMINI_API_KEY", "GOOGLE_AI_STUDIO_KEY", "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
    ),
    "mistral": ("MISTRAL_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "cerebras": ("CEREBRAS_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "cohere": ("COHERE_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
    "fireworks": ("FIREWORKS_API_KEY",),
    "huggingface": ("HUGGINGFACE_API_KEY", "HF_TOKEN"),
    "github": ("GITHUB_TOKEN", "OPENROUTER_API_KEY"),
    "kimi": ("KIMI_API_KEY",),
}


def provider_is_configured(provider: str) -> bool:
    """Avoid advertising static models whose provider cannot execute chat."""
    if provider == "ollama":
        return True
    if provider == "cloudflare":
        return bool(
            os.getenv("CLOUDFLARE_AI_WORKERS_API")
            and os.getenv("CLOUDFLARE_ACCOUNT_ID")
        )
    return any(os.getenv(name) for name in PROVIDER_KEY_ENVS.get(provider, ()))


def chat_capable_model_ids(models) -> List[str]:
    """Return only executable, configured chat entries for ai-coder."""
    return [
        model.id for model in models
        if "chat" in (getattr(model, "capabilities", None) or set())
        and getattr(model, "provider", "") in SUPPORTED_CHAT_PROVIDERS
        and provider_is_configured(getattr(model, "provider", ""))
    ]


GUEST_FREE_PROVIDER_KEYS = {
    "mistral": "MISTRAL_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
}

NVIDIA_AICODER_FREE_MODELS = {
    "nvidia/poolside/laguna-xs-2.1",
    "nvidia/z-ai/glm-5.2",
    "nvidia/minimaxai/minimax-m3",
    "nvidia/openai/gpt-oss-120b",
    "nvidia/openai/gpt-oss-20b",
    "nvidia/nvidia/nemotron-3-super-120b-a12b",
    "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nvidia/nemotron-3-nano-30b-a3b",
    "nvidia/nvidia/nemotron-nano-3-30b-a3b",
    "nvidia/nvidia/nvidia-nemotron-nano-9b-v2",
    "nvidia/ibm/granite-34b-code-instruct",
    "nvidia/ibm/granite-8b-code-instruct",
    "nvidia/google/codegemma-7b",
    "nvidia/google/codegemma-1.1-7b",
    "nvidia/deepseek-ai/deepseek-coder-6.7b-instruct",
    "nvidia/bigcode/starcoder2-15b",
    "nvidia/meta/codellama-70b",
}

REGISTERED_FREE_PROVIDER_KEYS = {
    "mistral": "MISTRAL_API_KEY",
    "groq": "GROQ_API_KEY",
    "cerebras": "CEREBRAS_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "cloudflare": "CLOUDFLARE_AI_WORKERS_API",
    "huggingface": "HUGGINGFACE_API_KEY",
}

def verified_guest_extension(model: str, entry=None) -> bool:
    from ..services.model_capabilities import confirmed_free_probe
    entry = entry or next((m for m in (registry._cache or []) if m.id == model), None)
    if not entry or entry.id != model or entry.availability != "ok":
        return False
    if "chat" not in entry.verified_capabilities or not availability_service.is_available(model):
        return False
    if not provider_is_configured(entry.provider) or entry.free_status == "paid":
        return False
    if entry.provider == "openrouter":
        return confirmed_free_probe(entry)
    if entry.provider == "nvidia":
        return is_public_free_nvidia_model(model)
    # Account-level free credits are not automatically permission to serve
    # anonymous public users. Explicit model grants are separate from probing.
    return (os.getenv("CAPABILITY_GUEST_CONFIRMED", "").lower() in {"1", "true", "yes"}
            and model in {x.strip() for x in os.getenv("CAPABILITY_GUEST_MODEL_IDS", "").split(",") if x.strip()}
            and confirmed_free_probe(entry))


def is_guest_free_model(model: str) -> bool:
    """Guest policy: curated Ollama plus configured Mistral/NVIDIA chat models."""
    if model.startswith("ollama/"):
        return model in FREE_MODELS_OLLAMA
    if verified_guest_extension(model):
        return True
    provider = model.split("/", 1)[0]
    env_name = GUEST_FREE_PROVIDER_KEYS.get(provider)
    if not env_name or not os.getenv(env_name):
        return False
    if provider == "mistral":
        return True
    if provider == "nvidia":
        return is_public_free_nvidia_model(model)
    return False

def guest_free_model_ids(models) -> List[str]:
    return [
        model.id for model in models
        if "chat" in (getattr(model, "capabilities", None) or set())
        and (is_guest_free_model(model.id) or verified_guest_extension(model.id, model))
    ]


# Officially documented text-generation Free Tier models (2026-11-29).
# https://ai.google.dev/gemini-api/docs/pricing
# A free price column is not proof that our key's project uses the Free Tier.
# Operators must explicitly attest that every configured Gemini credential
# used by the adapter has no billable overage before granting these IDs.
GEMINI_DOCUMENTED_FREE_TEXT_IDS = frozenset({
    "gemini/gemini-3.8-flash",
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.5-flash-lite",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-flash-lite",
})

def is_confirmed_free_gemini(model: str) -> bool:
    if os.getenv("TRIFORCE_GEMINI_FREE_CONFIRMED", "").lower() not in {"1", "true", "yes"}:
        return False
    ids = {value.strip() for value in os.getenv("TRIFORCE_GEMINI_FREE_MODEL_IDS", "").split(",") if value.strip()}
    return (model in GEMINI_DOCUMENTED_FREE_TEXT_IDS and model in ids
            and any(os.getenv(k) for k in ("GEMINI_API_KEY", "GOOGLE_AI_STUDIO_KEY", "GOOGLE_API_KEY")))


def is_registered_free_model(model: str) -> bool:
    """Registered users may use verified self-hosted models and free providers."""
    if verified_guest_extension(model):
        return True
    if model.startswith("ollama/"):
        return model in FREE_MODELS_OLLAMA or model in LOCAL_OLLAMA_MODELS
    if model.startswith("gemini/"):
        return is_confirmed_free_gemini(model)
    if model == OPENROUTER_FREE_ROUTER:
        return bool(os.getenv("OPENROUTER_API_KEY"))
    if model.startswith("openrouter/") and model.endswith(":free"):
        return bool(os.getenv("OPENROUTER_API_KEY"))
    provider = model.split("/", 1)[0]
    if provider == "nvidia":
        return is_public_free_nvidia_model(model)
    env_name = REGISTERED_FREE_PROVIDER_KEYS.get(provider)
    return bool(env_name and (os.getenv(env_name) or (env_name == "HUGGINGFACE_API_KEY" and os.getenv("HF_TOKEN"))))


def registered_free_model_ids(models) -> List[str]:
    return [
        model.id for model in models
        if "chat" in (getattr(model, "capabilities", None) or set())
        and is_registered_free_model(model.id)
    ]


# ── Curated HTTP-200 model list ─────────────────────────────────────────────
# There is no guest catalog anymore. Authenticated callers (AILinux login
# or AI Adventure app key) see the same curated list: models whose
# last capability probe or real inference returned HTTP 200 with valid
# output, from every configured provider with quota. Failures drop out;
# the hourly registry cycle re-probes and re-admits recovered models.

def is_curated_model(entry, capability: str = "chat") -> bool:
    if entry is None:
        return False
    # Consult the capability store directly so real runtime successes and
    # failures take effect immediately, not only at the hourly projection.
    try:
        from ..services.model_capabilities import get_store
        record = get_store().get(entry.id)
    except Exception:
        record = None
    if record is not None:
        if record.effective_availability() != "ok":
            return False
        if capability not in record.verified_capabilities():
            return False
    else:
        if getattr(entry, "availability", None) != "ok":
            return False
        if capability not in (getattr(entry, "verified_capabilities", None) or []):
            return False
    if getattr(entry, "provider", "") not in SUPPORTED_CHAT_PROVIDERS:
        return False
    if not provider_is_configured(entry.provider):
        return False
    if entry.provider == "openrouter" and not entry.id.endswith(":free"):
        return False
    # Gemini free price column is not proof of a free-tier project: a
    # billing-linked AI Studio key bills overage. Curated (app/login)
    # admission therefore needs the same explicit free attestation as
    # registered free models, never probe success alone.
    if entry.provider == "gemini" and not is_confirmed_free_gemini(entry.id):
        return False
    return availability_service.is_available(entry.id)


def curated_model_ids(models, capability: str = "chat") -> List[str]:
    return [m.id for m in models if is_curated_model(m, capability)]


def is_curated_chat_model(model: str) -> bool:
    entry = next((m for m in (registry._cache or []) if m.id == model), None)
    return is_curated_model(entry, "chat")


COPA_OCR_MODEL_ID = "mistral/mistral-ocr-latest"


def user_has_copa_entitlement(user_id: Optional[str]) -> bool:
    if not user_id or user_id == "anonymous" or str(user_id).startswith("app:"):
        return False
    try:
        from .client_auth import USER_REGISTRY, get_user_entitlements
        user = USER_REGISTRY.get(str(user_id).lower().strip()) or {}
        return bool(get_user_entitlements(user).get("copa_ocr"))
    except Exception:
        return False


# ── Scoped app keys ─────────────────────────────────────────────────────────
# Callers without an AILinux login present a revocable app key; the server
# stores only its SHA-256 (<PREFIX>_APP_KEY_SHA256) or, in the server .env
# only, the key itself (<PREFIX>_APP_KEY). Scope per app is the curated
# chat list plus its own daily token budget and rate limit. Keys never
# ship in a browser: the website key lives server-side in WordPress and
# is only sent server-to-server by the WP proxy.
APP_KEY_APPS = {
    "ai-adventure": {
        "env_prefix": "AI_ADVENTURE",
        "name": "AI Adventure",
        "daily_default": 2000000,
        "per_minute_default": 120,
    },
    "ailinux-website": {
        "env_prefix": "AILINUX_WEBSITE",
        "name": "AILinux Website",
        "daily_default": 500000,
        "per_minute_default": 30,
    },
    "ailinux-desktop": {
        "env_prefix": "AILINUX_DESKTOP",
        "name": "AILinux Desktop",
        "daily_default": 500000,
        "per_minute_default": 60,
    },
}


def _app_key_matches(value: Optional[str], env_prefix: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    digest = hashlib.sha256(value.encode()).hexdigest()
    expected = (os.getenv(f"{env_prefix}_APP_KEY_SHA256") or "").strip().lower()
    if expected:
        return hmac.compare_digest(digest, expected)
    plain = os.getenv(f"{env_prefix}_APP_KEY") or ""
    return bool(plain) and hmac.compare_digest(
        digest, hashlib.sha256(plain.encode()).hexdigest())


def resolve_app_key(value: Optional[str]) -> Optional[str]:
    """Return the app id for a valid scoped app key, else None."""
    for app_id, cfg in APP_KEY_APPS.items():
        if _app_key_matches(value, cfg["env_prefix"]):
            return app_id
    return None


def is_ai_adventure_app_key(value: Optional[str]) -> bool:
    return _app_key_matches(value, "AI_ADVENTURE")


def app_id_from_user(user_id: Optional[str]) -> Optional[str]:
    if isinstance(user_id, str) and user_id.startswith("app:"):
        app_id = user_id[4:]
        if app_id in APP_KEY_APPS:
            return app_id
    return None


_app_usage: dict = {}


def _usage_for(app_id: str) -> dict:
    return _app_usage.setdefault(
        app_id, {"day": "", "tokens": 0, "minute": 0, "requests": 0})


def check_app_budget(app_id: str = "ai-adventure") -> None:
    cfg = APP_KEY_APPS.get(app_id) or APP_KEY_APPS["ai-adventure"]
    usage = _usage_for(app_id)
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if usage["day"] != day:
        usage.update(day=day, tokens=0)
    try:
        daily = max(0, int(os.getenv(
            f"{cfg['env_prefix']}_DAILY_TOKEN_LIMIT",
            str(cfg["daily_default"]))))
    except ValueError:
        daily = cfg["daily_default"]
    if daily and usage["tokens"] >= daily:
        raise HTTPException(429, {"error": "app_daily_budget_exhausted",
                                  "retryable": True})
    minute = int(now // 60)
    if usage["minute"] != minute:
        usage.update(minute=minute, requests=0)
    try:
        per_minute = max(1, int(os.getenv(
            f"{cfg['env_prefix']}_REQUESTS_PER_MINUTE",
            str(cfg["per_minute_default"]))))
    except ValueError:
        per_minute = cfg["per_minute_default"]
    if usage["requests"] >= per_minute:
        raise HTTPException(429, {"error": "app_rate_limited", "retryable": True},
                            headers={"Retry-After": "30"})
    usage["requests"] += 1


def track_app_tokens(tokens: Optional[int],
                     app_id: str = "ai-adventure") -> None:
    if tokens:
        usage = _usage_for(app_id)
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time()))
        if usage["day"] != day:
            usage.update(day=day, tokens=0)
        usage["tokens"] = int(usage.get("tokens", 0)) + int(tokens)


def resolve_caller(authorization, x_user_id, x_app_key):
    """Return (user_id, tier, is_app). Invalid app key fails closed."""
    if isinstance(x_app_key, str) and x_app_key:
        app_id = resolve_app_key(x_app_key)
        if not app_id:
            raise HTTPException(401, {"error": "invalid_app_key"})
        return f"app:{app_id}", UserTier.REGISTERED, True
    user_id, tier = get_user_and_tier_from_headers(authorization, x_user_id)
    return user_id, tier, False


def require_authenticated_caller(user_id, tier, is_app) -> None:
    """Curated inference is not public guest access.

    The list can contain paid provider models, so anonymous callers must not
    receive it or spend provider quota. AILinux-login apps use their JWT;
    AI Adventure uses its scoped, budgeted app key.
    """
    if is_app:
        return
    if not user_id or user_id == "anonymous" or tier == UserTier.GUEST:
        raise HTTPException(401, {"error": "authentication_required"})


def get_default_ollama_model() -> str:
    """Schnelles lokales Default-Modell für alle Tiers."""
    return normalize_ollama_model(LOCAL_FALLBACK_MODEL)


def get_default_model(tier: UserTier) -> str:
    """Zuverlässiges lokales Default-Modell für alle Tiers."""
    # Cloud-Free-Modelle bleiben auswählbar, sind aber nicht mehr der
    # latenzkritische Default- und Notfallpfad.
    return LOCAL_FALLBACK_MODEL


def normalize_ollama_model(model: str) -> str:
    """Normalisiere Model-ID für Ollama"""
    if model.startswith("ollama/"):
        return model[7:]  # Entferne "ollama/" Prefix
    return model


def normalize_openrouter_model(model: str) -> str:
    """Normalisiere Model-ID für OpenRouter"""
    if model.startswith("openrouter/"):
        return model[11:]  # Entferne "openrouter/" Prefix
    return model


def route_cloud_model(model: str) -> tuple[str, str]:
    """
    Entscheidet Provider und provider-spezifische Model-ID.

    Wichtig:
    - openrouter/<vendor>/<model> geht zu OpenRouter als <vendor>/<model>
    - mistral/<model> geht NICHT zu OpenRouter
    - unbekannte vendor/model IDs bleiben OpenRouter-kompatibel
    """
    if model.startswith("openrouter/"):
        return "openrouter", model[len("openrouter/"):]

    if model.startswith("mistral/"):
        return "mistral", model[len("mistral/"):]

    if model.startswith("groq/"):
        return "groq", model[len("groq/"):]

    if model.startswith("gemini/"):
        return "gemini", model[len("gemini/"):]

    if model.startswith("cerebras/"):
        return "cerebras", model[len("cerebras/"):]

    if model.startswith("cloudflare/"):
        return "cloudflare", model[len("cloudflare/"):]

    # OpenRouter-native IDs wie mistralai/mistral-large, anthropic/..., openai/...
    return "openrouter", model


MAX_CHAT_IMAGES = 8
MAX_CHAT_IMAGE_DATA_CHARS = int(8 * 1024 * 1024 * 1.4)
MAX_CHAT_TEXT_BLOCK_CHARS = 400_000


def _validate_chat_content(content: Any) -> None:
    if isinstance(content, str):
        return
    if not isinstance(content, list):
        raise HTTPException(400, "message content must be a string or content-block list")
    image_count = 0
    for part in content:
        if not isinstance(part, dict):
            raise HTTPException(400, "multimodal content blocks must be objects")
        kind = part.get("type")
        if kind in {"text", "input_text"}:
            text = str(part.get("text") or "")
            if len(text) > MAX_CHAT_TEXT_BLOCK_CHARS:
                raise HTTPException(413, "text attachment block too large")
            continue
        if kind in {"image_url", "input_image"}:
            image_count += 1
            if image_count > MAX_CHAT_IMAGES:
                raise HTTPException(413, f"too many images (max {MAX_CHAT_IMAGES})")
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str) or not url.startswith("data:image/") or ";base64," not in url:
                raise HTTPException(400, "images must use data:image/...;base64 URLs")
            if len(url) > MAX_CHAT_IMAGE_DATA_CHARS:
                raise HTTPException(413, "image attachment too large")
            continue
        raise HTTPException(400, f"unsupported content block type: {kind}")


def _content_has_image(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") in {"image_url", "input_image", "image"}:
            return True
    return False


def _messages_have_images(messages: List[dict]) -> bool:
    return any(_content_has_image(item.get("content")) for item in messages if isinstance(item, dict))


def _ollama_multimodal_messages(messages: List[dict]) -> List[dict]:
    """Translate normalized image_url blocks to Ollama's message.images format."""
    converted: List[dict] = []
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        content = item.get("content")
        if not isinstance(content, list):
            converted.append(item)
            continue
        text: list[str] = []
        images: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in {"text", "input_text"}:
                text.append(str(part.get("text") or ""))
                continue
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if isinstance(url, str) and url.startswith("data:image/") and "," in url:
                images.append(url.split(",", 1)[1])
        item["content"] = "\n".join(chunk for chunk in text if chunk)
        if images:
            item["images"] = images
        converted.append(item)
    return converted


def _require_model_cooldown(model: str) -> None:
    if not availability_service.is_available(model):
        retry = availability_service.retry_after_seconds(model)
        raise HTTPException(503, detail={"error": "model_in_cooldown", "model": model,
                                        "retryable": True, "retry_after": retry},
                            headers={"Retry-After": str(retry)})


async def call_ollama(
    model: str,
    messages: List[dict],
    temperature: float = 0.7,
    max_tokens: int = 4096,
    is_fallback: bool = False,
    tools: Optional[List[dict[str, Any]]] = None,
    tool_choice: Any = "auto",
    allow_model_fallback: bool = True,
    trust_env: bool = True,
) -> dict:
    """Call Ollama with node failover; model fallback is opt-out for legacy callers."""

    from app.services.ollama_node_router import ollama_candidates

    model_name = normalize_ollama_model(model)
    _require_model_cooldown(f"ollama/{model_name}")
    payload = {
        "model": model_name,
        "messages": _ollama_multimodal_messages(messages),
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_predict": max_tokens,
        },
    }
    native_tools = normalize_tools(tools)
    tool_transport = "native" if native_tools else "none"
    if native_tools:
        payload["tools"] = native_tools

    last_status: int | None = None
    last_error = ""
    saw_timeout = False
    endpoints = ollama_candidates(model_name)

    client_options = {} if trust_env else {"trust_env": False}
    async with httpx.AsyncClient(timeout=300.0, **client_options) as client:
        for endpoint in endpoints:
            try:
                request_payload = payload
                response = await client.post(
                    f"{endpoint.base_url}/api/chat",
                    json=request_payload,
                )

                # Not every Ollama model is tool-trained. Preserve chat by
                # retrying the same node without native tools.
                if response.status_code in (400, 404, 422) and payload.get("tools"):
                    fallback_payload = dict(payload)
                    fallback_payload.pop("tools", None)
                    tool_transport = "text_fallback"
                    request_payload = fallback_payload
                    response = await client.post(
                        f"{endpoint.base_url}/api/chat",
                        json=request_payload,
                    )

                if response.status_code != 200:
                    last_status = int(response.status_code)
                    last_error = response.text
                    logger.warning(
                        "Ollama node %s returned HTTP %s for %s",
                        endpoint.node_id, response.status_code, model_name,
                    )
                    # Do not retry an exhausted free-tier request on another
                    # account/node. Legacy premium/internal behavior is retained.
                    if last_status == 402 or (not allow_model_fallback and last_status == 429):
                        break
                    continue

                result = response.json()
                message = result.get("message") or {}
                content = message.get("content") or ""
                tool_calls = message.get("tool_calls") or []
                done_reason = result.get("done_reason")

                if not content and not tool_calls:
                    if done_reason == "length":
                        raise HTTPException(
                            502,
                            detail={
                                "error": "ollama_response_truncated",
                                "message": "Ollama exhausted max_tokens before producing an answer",
                                "model": model_name,
                                "finish_reason": "length",
                            },
                        )
                    raise HTTPException(
                        502,
                        detail={
                            "error": "empty_ollama_response",
                            "message": "Ollama returned no assistant content or tool calls",
                            "model": model_name,
                            "finish_reason": done_reason,
                        },
                    )

                availability_service.mark_success(f"ollama/{model_name}")
                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": content,
                            "tool_calls": tool_calls,
                        },
                        "finish_reason": done_reason or "stop",
                    }],
                    "usage": {
                        "total_tokens": result.get("eval_count", 0) + result.get("prompt_eval_count", 0)
                    },
                    "model_used": model_name,
                    "is_fallback": is_fallback,
                    "tool_transport": tool_transport,
                    "provider_diagnostics": {
                        "ollama_node": endpoint.node_id,
                    },
                }
            except HTTPException:
                raise
            except httpx.TimeoutException:
                saw_timeout = True
                logger.warning("Ollama node %s timed out for %s", endpoint.node_id, model_name)
                continue
            except httpx.ConnectError:
                logger.warning("Ollama node %s unreachable for %s", endpoint.node_id, model_name)
                continue

    if last_status in (401, 402, 403, 404, 429):
        # Record the terminal upstream failure, not a successful fallback.
        error_kind = ("quota exhausted" if last_status == 429 and
                      any(word in last_error.lower() for word in ("quota", "exhausted"))
                      else "upstream rejected request")
        availability_service.mark_error(f"ollama/{model_name}", last_status, error_kind)

    # A pinned self-hosted model must not silently switch to an unrelated
    # Ollama Cloud model (or a different user's GPU node) when it is offline.
    from app.services.ollama_node_router import LOCAL_OLLAMA_PLACEMENT
    if model_name in LOCAL_OLLAMA_PLACEMENT:
        raise HTTPException(
            status_code=503,
            detail={"error": "pinned_ollama_node_unavailable",
                    "model": model_name,
                    "message": "Assigned self-hosted Ollama worker is unavailable"},
        )

    # Existing Cloud-only fallback policy remains unchanged.
    fallback_name = normalize_ollama_model(LOCAL_FALLBACK_MODEL)
    if (
        allow_model_fallback
        and not is_fallback
        and model_name != fallback_name
        and last_status not in (401, 402, 403, 404)
        and not _messages_have_images(messages)
    ):
        logger.warning(
            "All Ollama nodes failed for %s - falling back to %s",
            model,
            LOCAL_FALLBACK_MODEL,
        )
        fallback_result = await call_ollama(
            model=LOCAL_FALLBACK_MODEL,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            is_fallback=True,
            tools=tools,
            tool_choice=tool_choice,
        )
        fallback_result["fallback_from"] = model
        fallback_result["fallback_to"] = LOCAL_FALLBACK_MODEL
        return fallback_result

    if saw_timeout and last_status is None:
        raise HTTPException(504, "Ollama Timeout")
    if last_status is not None:
        raise HTTPException(
            status_code=last_status,
            detail=f"Ollama Error: {last_error}",
        )
    raise HTTPException(503, "Ollama Backend nicht erreichbar")

async def call_openrouter(
    model: str,
    messages: List[dict],
    temperature: float = 0.7,
    max_tokens: int = 4096
) -> dict:
    """Call OpenRouter API (für Pro/Enterprise) mit Ollama-Fallback bei 402"""

    # Normalisiere Model-Name
    model_name = normalize_openrouter_model(model)
    canonical_id = f"openrouter/{model_name}"
    _require_model_cooldown(canonical_id)

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://ailinux.me",
        "X-Title": "AILinux Client"
    }

    payload = {
        "model": model_name,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            f"{OPENROUTER_BASE_URL}/chat/completions",
            headers=headers,
            json=payload
        )

        # Bei 402 (Payment Required) → Fallback zu Ollama
        if response.status_code in (402, 429, 500, 502, 503, 504):
            logger.warning(f"OpenRouter {response.status_code} für {model} - Fallback zu Ollama")
            # Markiere Model als unavailable
            availability_service.mark_error(canonical_id, response.status_code, response.text)
            # Do not silently spend a second cloud allowance after a billing failure.
            if response.status_code == 402 and ":cloud" in LOCAL_FALLBACK_MODEL:
                raise HTTPException(402, "OpenRouter quota or payment required")
            return await call_ollama(
                model=LOCAL_FALLBACK_MODEL,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens
            )

        if response.status_code != 200:
            error_text = response.text
            raise HTTPException(
                status_code=response.status_code,
                detail=f"OpenRouter Error: {error_text}"
            )

        return response.json()


async def call_registered_model(
    model: str,
    messages: List[dict],
    temperature: float = 0.7,
    max_tokens: int = 4096,
    tools: Optional[List[dict[str, Any]]] = None,
    tool_choice: Any = "auto",
) -> dict:
    """Call any chat-capable registry model through the normalized adapter."""
    _require_model_cooldown(registry.normalize_model_id(model))
    model_info = await registry.get_model(model)
    if not model_info or "chat" not in model_info.capabilities:
        raise HTTPException(404, f"Chat model not available: {model}")
    if _messages_have_images(messages) and "vision" not in model_info.capabilities:
        raise HTTPException(400, f"Selected model does not support vision: {model}")

    try:
        result = await chat_completion(
            model_info,
            model,
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
        )
    except HTTPException as exc:
        # Provider discovery can advertise models that the configured account
        # cannot actually invoke (notably NVIDIA NIM account-scoped functions).
        # Feed real execution failures back into the availability filter so a
        # broken model disappears from subsequent /client/models responses.
        availability_service.mark_error(model, exc.status_code, str(exc.detail))
        raise

    content = result.get("content", "")
    tool_calls = result.get("tool_calls") or []
    provider_diagnostics = result.get("provider_diagnostics") if isinstance(result.get("provider_diagnostics"), dict) else {}
    if not str(content or "").strip() and not tool_calls:
        detail = {
            "error": "empty_provider_response",
            "provider": str(model_info.provider),
            "requested_model": model,
            "model_used": result.get("model_used") or model,
            "retryable": True,
            "retry_after": 2,
            "provider_diagnostics": provider_diagnostics,
        }
        logger.warning("Provider returned empty assistant response: %s", detail)
        # A reasoning model can exhaust a caller's output budget. That is
        # not evidence that the whole model is unavailable to other callers.
        raise HTTPException(status_code=502, detail=detail)
    if not result.get("is_fallback") and not result.get("fallback_from"):
        availability_service.mark_success(registry.normalize_model_id(model))
    prompt_tokens = sum(len(str(item.get("content", "")).split()) for item in messages)
    completion_tokens = len(content.split())
    return {
        "choices": [{"message": {
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls,
        }, "finish_reason": provider_diagnostics.get("finish_reason")}],
        "usage": {"total_tokens": result.get("usage_total") or prompt_tokens + completion_tokens},
        "model_used": result.get("model_used") or model,
        "is_fallback": False,
        "tool_transport": result.get("tool_transport", "native" if tools else "none"),
        "provider_diagnostics": provider_diagnostics,
    }


def _default_provider_retry_after(status: int) -> int | None:
    """Fallback retry hint used only when the provider supplied none."""
    if int(status) == 429:
        return 30
    if int(status) in {408, 500, 502, 503, 504}:
        return 5
    if int(status) == 524:
        return 15
    return None


@router.post("/chat", response_model=ChatResponse)
async def client_chat(
    request: ChatRequest,
    authorization: str = Header(None, alias="Authorization"),
    x_user_id: str = Header(None, alias="X-User-ID"),
    x_client_id: str = Header(None, alias="X-Client-ID"),
    x_aicoder_keepalive: str = Header("", alias="X-AICoder-Keepalive"),
    x_app_key: str = Header(None, alias="X-AILinux-App-Key"),
):
    """
    Chat-Endpoint für AILinux Client

    Tier-Routing:
    - GUEST: Ollama only, kein MCP, 50k/Tag
    - REGISTERED: Ollama + Free-Quota-Provider, MCP ✓, 100k/Tag
    - PRO: Alle Modelle, Ollama ∞, Cloud 250k/Tag
    - ENTERPRISE: Alle Modelle unlimited

    Headers (Priorität):
        1. Authorization: Bearer <JWT-Token> (aus /auth/login)
        2. X-User-ID: User-Email oder ID
        3. Ohne Header = Guest
    """
    if str(x_aicoder_keepalive or "").strip().lower() in {"1", "true", "json"}:
        async def stream_json_keepalive():
            started = time.monotonic()
            keepalive_count = 0
            requested_model = str(request.model or "default")
            logger.info("chat_keepalive_start model=%s", requested_model)
            task = asyncio.create_task(client_chat(
                request, authorization, x_user_id, x_client_id, "", x_app_key
            ))
            try:
                while not task.done():
                    # asyncio.wait_for(await task) re-raises a provider exception here,
                    # before the structured HTTPException handler below can serialize it.
                    # Poll task completion without consuming its result/exception; the
                    # post-loop await is the single place that converts success/failure
                    # into the final JSON envelope.
                    done, _pending = await asyncio.wait({task}, timeout=15.0)
                    if done:
                        break
                    keepalive_count += 1
                    elapsed = time.monotonic() - started
                    logger.info(
                        "chat_keepalive_tick model=%s count=%d elapsed=%.1fs provider_pending=%s",
                        requested_model, keepalive_count, elapsed, not task.done(),
                    )
                    # JSON permits insignificant leading whitespace. Sending it
                    # periodically keeps reverse proxies from treating a long
                    # provider inference as an idle origin connection.
                    yield (b" " * 2048) + b"\n"
                try:
                    result = await task
                    logger.info(
                        "chat_keepalive_complete model=%s keepalives=%d elapsed=%.1fs",
                        requested_model, keepalive_count, time.monotonic() - started,
                    )
                    if isinstance(result, BaseModel):
                        payload = result.model_dump(mode="json")
                    elif isinstance(result, dict):
                        payload = result
                    else:
                        payload = {"response": str(result)}
                    yield json.dumps(payload, ensure_ascii=False).encode("utf-8")
                except HTTPException as exc:
                    logger.warning(
                        "chat_keepalive_http_error model=%s status=%s keepalives=%d elapsed=%.1fs",
                        requested_model, exc.status_code, keepalive_count, time.monotonic() - started,
                    )
                    detail_retry_after = (
                        exc.detail.get("retry_after")
                        if isinstance(exc.detail, dict) else None
                    )
                    payload = {
                        "error": {
                            "status": int(exc.status_code),
                            "detail": exc.detail,
                            "retryable": int(exc.status_code) in {408, 429, 500, 502, 503, 504, 524},
                            "retry_after": (
                                int(detail_retry_after)
                                if isinstance(detail_retry_after, (int, float)) and detail_retry_after > 0
                                else _default_provider_retry_after(int(exc.status_code))
                            ),
                        }
                    }
                    yield json.dumps(payload, ensure_ascii=False).encode("utf-8")
                except Exception as exc:
                    logger.exception(
                        "Streaming chat failed model=%s keepalives=%d elapsed=%.1fs",
                        requested_model, keepalive_count, time.monotonic() - started,
                    )
                    payload = {
                        "error": {
                            "status": 500,
                            "detail": f"{type(exc).__name__}: {exc}",
                            "retryable": True,
                        }
                    }
                    yield json.dumps(payload, ensure_ascii=False).encode("utf-8")
            finally:
                if not task.done():
                    logger.warning(
                        "chat_keepalive_cancel model=%s keepalives=%d elapsed=%.1fs",
                        requested_model, keepalive_count, time.monotonic() - started,
                    )
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

        return StreamingResponse(
            stream_json_keepalive(),
            media_type="application/json",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    start_time = datetime.now()

    # User-ID ermitteln (Token hat Priorität); AI Adventure nutzt App-Key.
    user_id, tier, is_app = resolve_caller(authorization, x_user_id, x_app_key)
    require_authenticated_caller(user_id, tier, is_app)
    if is_app:
        check_app_budget(app_id_from_user(user_id) or 'ai-adventure')
        if request.tools:
            raise HTTPException(403, {"error": "tools_not_allowed_for_app"})
    logger.debug(f"Chat request: user={user_id}, auth={'yes' if authorization else 'no'}")


    # Messages bauen — unterstützt OpenAI messages[] und Legacy message.
    # Native tool-call continuation fields must survive this hop verbatim;
    # dropping tool_calls/tool_call_id creates an invalid provider history.
    if request.messages:
        messages = [m.model_dump(exclude_none=True) for m in request.messages]
    elif request.message:
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.message})
    else:
        raise HTTPException(400, "Either 'message' or 'messages' is required")

    # AILinux client-mode policy is mandatory and cannot be replaced by a caller
    # supplied system prompt. Merge all existing system content behind it.
    caller_system = "\n\n".join(
        str(item.get("content") or "")
        for item in messages
        if item.get("role") == "system" and isinstance(item.get("content"), str)
    ).strip()
    messages = [item for item in messages if item.get("role") != "system"]
    messages.insert(0, {"role": "system", "content": merge_system_policy(caller_system, mode="client")})

    for item in messages:
        _validate_chat_content(item.get("content"))

    # Model bestimmen: nur kuratierte HTTP-200-Modelle, für alle Caller.
    all_models = await registry.list_models()
    curated = curated_model_ids(all_models)
    model = request.model or next(
        (m for m in ("mistral/mistral-medium-latest",
                     "mistral/ministral-3b-latest") if m in curated),
        curated[0] if curated else get_default_model(tier))
    if model not in curated:
        raise HTTPException(403, {"error": "model_not_curated", "model": model,
                                  "curated_models": curated})

    # === APP: kuratierte Liste, keine Tools ===
    if is_app:
        if not is_app:  # app has its own global budget (check_app_budget)
            limit_check = tier_service.check_token_limit(user_id, model)
            if not limit_check["allowed"]:
                raise HTTPException(429, f"Token-Limit erreicht ({limit_check['limit']}/Tag)")
        if model.startswith("ollama/") or tier_service.is_ollama_model(model):
            if not model.startswith("ollama/"):
                model = f"ollama/{model}"
            result = await call_ollama(
                model=model,
                allow_model_fallback=False,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
            )
            backend = "ollama"
        else:
            result = await call_registered_model(
                model=model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                tools=None,
                tool_choice="none",
            )
            backend = model.split("/", 1)[0]

    # === REGISTERED: kuratierte Liste mit Login ===
    elif tier == UserTier.REGISTERED:
        limit_check = tier_service.check_token_limit(user_id, model)
        if not limit_check["allowed"]:
            raise HTTPException(429, f"Token-Limit erreicht ({limit_check['limit']}/Tag)")
        if model.startswith("ollama/") or tier_service.is_ollama_model(model):
            if not model.startswith("ollama/"):
                model = f"ollama/{model}"
            result = await call_ollama(
                model=model,
                allow_model_fallback=False,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                tools=request.tools,
                tool_choice=request.tool_choice,
            )
            backend = "ollama"
        else:
            result = await call_registered_model(
                model=model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                tools=request.tools,
                tool_choice=request.tool_choice,
            )
            backend = model.split("/", 1)[0]

    # === PRO / ENTERPRISE: all configured chat providers ===
    else:
        if model.startswith("ollama/") or tier_service.is_ollama_model(model):
            if not model.startswith("ollama/"):
                model = f"ollama/{model}"
            result = await call_ollama(
                model=model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                tools=request.tools,
                tool_choice=request.tool_choice,
            )
            backend = "ollama"
        else:
            if tier != UserTier.ENTERPRISE:
                limit_check = tier_service.check_token_limit(user_id, model)
                if not limit_check["allowed"]:
                    raise HTTPException(429, f"Token-Limit erreicht ({limit_check['limit']}/Tag). Nutze Ollama-Modelle für unlimited.")
            result = await call_registered_model(
                model=model,
                messages=messages,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                tools=request.tools,
                tool_choice=request.tool_choice,
            )
            backend = model.split("/", 1)[0] if "/" in model else "registry"

    # Response extrahieren (text plus provider-native tool calls)
    response_message = result.get("choices", [{}])[0].get("message", {})
    response_text = response_message.get("content", "") or ""
    tool_calls = response_message.get("tool_calls") or []
    tokens = result.get("usage", {}).get("total_tokens")
    latency = int((datetime.now() - start_time).total_seconds() * 1000)
    fallback_used = result.get("is_fallback", False)
    
    # Bei Fallback: Model aktualisieren
    if fallback_used:
        model = f"ollama/{result.get('model_used', 'ministral-3:14b')}"

    # Prüfen ob Ollama unlimited (Pro/Enterprise mit Ollama-Modell)
    is_ollama = tier_service.is_ollama_model(model) or backend == "ollama"
    is_unlimited = (tier in (UserTier.PRO, UserTier.ENTERPRISE) and is_ollama) or tier == UserTier.ENTERPRISE

    # Tokens tracken - NUR bei erfolgreicher Operation und NICHT für unlimited Ollama
    if is_app:
        track_app_tokens(tokens, app_id_from_user(user_id) or 'ai-adventure')
    if tokens and not is_app and user_id != "anonymous" and (response_text or tool_calls):
        # Pro mit Ollama = nicht tracken (unlimited)
        if not (tier == UserTier.PRO and is_ollama):
            tier_service.track_tokens(user_id, tokens, model)

    return ChatResponse(
        response=response_text,
        model=model,
        tier="app" if is_app else tier.value,
        backend=backend,
        tool_calls=tool_calls,
        tokens_used=tokens if not is_unlimited else None,  # Nicht anzeigen wenn unlimited
        tokens_unlimited=is_unlimited,
        latency_ms=latency,
        fallback_used=fallback_used,
        tool_transport=result.get("tool_transport", "native" if request.tools else "none"),
        finish_reason=((result.get("choices") or [{}])[0].get("finish_reason") if isinstance((result.get("choices") or [{}])[0], dict) else None),
        provider_diagnostics=(result.get("provider_diagnostics") if isinstance(result.get("provider_diagnostics"), dict) else {}),
    )


async def _stream_ollama_text(
    model: str,
    messages: List[dict],
    *,
    temperature: float = 0.7,
    max_tokens: int = 4096,
):
    """Yield genuine Ollama deltas with node failover before streaming starts."""
    from app.services.ollama_node_router import ollama_candidates

    model_name = normalize_ollama_model(model)
    _require_model_cooldown(f"ollama/{model_name}")
    payload = {
        "model": model_name,
        "messages": _ollama_multimodal_messages(messages),
        "stream": True,
        "options": {"temperature": temperature, "num_predict": max_tokens},
    }
    last_status: int | None = None
    last_error = ""
    saw_timeout = False

    for endpoint in ollama_candidates(model_name):
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                async with client.stream(
                    "POST", f"{endpoint.base_url}/api/chat", json=payload
                ) as response:
                    if response.status_code != 200:
                        last_status = int(response.status_code)
                        last_error = (await response.aread()).decode(
                            "utf-8", errors="replace"
                        )
                        logger.warning(
                            "Ollama stream node %s returned HTTP %s for %s",
                            endpoint.node_id, response.status_code, model_name,
                        )
                        if last_status in (402, 429):
                            break
                        continue
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            data = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        message = data.get("message") or {}
                        text = message.get("content") if isinstance(message, dict) else ""
                        if text:
                            yield str(text)
                    return
        except httpx.ConnectError:
            logger.warning("Ollama stream node %s unreachable", endpoint.node_id)
            continue
        except httpx.TimeoutException:
            saw_timeout = True
            logger.warning("Ollama stream node %s timed out", endpoint.node_id)
            continue

    if saw_timeout and last_status is None:
        raise HTTPException(504, "Ollama Timeout")
    if last_status is not None:
        raise HTTPException(last_status, f"Ollama Error: {last_error[:1000]}")
    raise HTTPException(503, "Ollama Backend nicht erreichbar")


@router.post("/chat/stream")
async def client_chat_stream(
    request: ChatRequest,
    authorization: str = Header(None, alias="Authorization"),
    x_user_id: str = Header(None, alias="X-User-ID"),
    x_app_key: str = Header(None, alias="X-AILinux-App-Key"),
):
    """NDJSON token stream for text chat without native tool-call deltas.

    Tool-enabled conversations deliberately stay on /client/chat so function
    arguments are complete before Loom's lease and one-shot approval policy sees
    them. This endpoint never simulates streaming from a completed response.
    """
    if request.tools:
        raise HTTPException(400, "Tool-enabled chat must use /v1/client/chat")

    user_id, tier, is_app = resolve_caller(authorization, x_user_id, x_app_key)
    require_authenticated_caller(user_id, tier, is_app)
    if is_app:
        check_app_budget(app_id_from_user(user_id) or 'ai-adventure')
    if request.messages:
        messages = [m.model_dump(exclude_none=True) for m in request.messages]
    elif request.message:
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.message})
    else:
        raise HTTPException(400, "Either 'message' or 'messages' is required")

    caller_system = "\n\n".join(
        str(item.get("content") or "")
        for item in messages
        if item.get("role") == "system" and isinstance(item.get("content"), str)
    ).strip()
    messages = [item for item in messages if item.get("role") != "system"]
    messages.insert(0, {"role": "system", "content": merge_system_policy(caller_system, mode="client")})
    for item in messages:
        _validate_chat_content(item.get("content"))

    curated = curated_model_ids(await registry.list_models())
    model = request.model or (curated[0] if curated else get_default_model(tier))
    if model not in curated:
        raise HTTPException(403, {"error": "model_not_curated", "model": model,
                                  "curated_models": curated})

    is_ollama = model.startswith("ollama/") or tier_service.is_ollama_model(model)
    if is_ollama and not model.startswith("ollama/"):
        model = f"ollama/{model}"

    if tier != UserTier.ENTERPRISE and not is_app:
        limit_check = tier_service.check_token_limit(user_id, model)
        if not limit_check["allowed"]:
            raise HTTPException(429, f"Token-Limit erreicht ({limit_check['limit']}/Tag)")

    model_info = None
    if not is_ollama:
        model_info = await registry.get_model(model)
        if not model_info or "chat" not in model_info.capabilities:
            raise HTTPException(404, f"Chat model not available: {model}")
        if _messages_have_images(messages) and "vision" not in model_info.capabilities:
            raise HTTPException(400, f"Selected model does not support vision: {model}")

    backend = "ollama" if is_ollama else str(model_info.provider)
    _require_model_cooldown(registry.normalize_model_id(model))

    async def ndjson_stream():
        started = time.monotonic()
        full: list[str] = []
        yield json.dumps({"type": "start", "model": model, "backend": backend}, ensure_ascii=False) + "\n"
        try:
            source = (
                _stream_ollama_text(
                    model, messages,
                    temperature=request.temperature,
                    max_tokens=request.max_tokens,
                )
                if is_ollama else
                stream_completion(
                    model_info, model, messages,
                    temperature=request.temperature,
                    max_tokens=request.max_tokens,
                )
            )
            async for text in source:
                full.append(text)
                yield json.dumps({"type": "delta", "text": text}, ensure_ascii=False) + "\n"
            combined = "".join(full)
            if not combined.strip():
                raise HTTPException(502, {"error": "empty_stream_response", "model": model})
            approx_tokens = max(1, len(combined.split()) + sum(len(str(m.get("content", "")).split()) for m in messages))
            unlimited = tier == UserTier.ENTERPRISE or (tier == UserTier.PRO and is_ollama)
            if is_app:
                track_app_tokens(approx_tokens, app_id_from_user(user_id) or 'ai-adventure')
            elif user_id != "anonymous" and not unlimited:
                tier_service.track_tokens(user_id, approx_tokens, model)
            availability_service.mark_success(model)
            yield json.dumps({
                "type": "done", "model": model, "backend": backend,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "tokens_used": None if unlimited else approx_tokens,
                "tokens_unlimited": unlimited,
            }, ensure_ascii=False) + "\n"
        except HTTPException as exc:
            availability_service.mark_error(model, exc.status_code, str(exc.detail))
            yield json.dumps({
                "type": "error", "status": exc.status_code, "detail": exc.detail,
            }, ensure_ascii=False, default=str) + "\n"
        except Exception as exc:
            logger.exception("client chat streaming failed model=%s", model)
            if model_info is not None:
                availability_service.mark_error(model, 502, str(exc))
            yield json.dumps({"type": "error", "status": 502, "detail": str(exc)[:1000]}, ensure_ascii=False) + "\n"

    return StreamingResponse(
        ndjson_stream(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/models", response_model=ModelsResponse)
async def get_client_models(
    authorization: str = Header(None),
    x_user_id: str = Header(None, alias="X-User-ID"),
    x_app_key: str = Header(None, alias="X-AILinux-App-Key"),
):
    """Curated HTTP-200 model list under the known path.

    No guest catalog: AILinux-login apps (AICoder, CopaOCR, ...) and the
    AI Adventure app key receive only models whose capability probe / real
    inference last returned HTTP 200. Anonymous callers receive 401.
    CopaOCR entitlement additionally surfaces the Mistral OCR model.
    """
    user_id, tier, is_app = resolve_caller(authorization, x_user_id, x_app_key)
    require_authenticated_caller(user_id, tier, is_app)
    all_models = await registry.list_models()
    by_id = {entry.id: entry for entry in all_models}
    models = curated_model_ids(all_models)
    if user_has_copa_entitlement(user_id):
        ocr_entry = by_id.get(COPA_OCR_MODEL_ID)
        if is_curated_model(ocr_entry, "ocr") and COPA_OCR_MODEL_ID not in models:
            models.append(COPA_OCR_MODEL_ID)
    from ..services.model_capabilities import confirmed_free_probe, get_store
    store = get_store()
    model_details = []
    verified_free_models = []
    for model_id in models:
        entry = by_id[model_id]
        detail = entry.to_dict()
        detail["eligible_for_tier"] = True
        detail["active"] = True
        detail["curated"] = True
        record = store.get(model_id)
        if record is not None:
            detail["last_verified_at"] = max(record.verified_at.values(), default=0) or None
            detail["last_checked_at"] = record.probed_at or record.runtime_at or None
        detail["free_badge"] = bool(
            entry.free_status == "catalog_free"
            or (entry.provider == "nvidia" and is_public_free_nvidia_model(entry.id))
            or (entry.provider == "gemini" and is_confirmed_free_gemini(entry.id)))
        if confirmed_free_probe(entry) and "chat" in detail.get("verified_capabilities", []):
            verified_free_models.append(model_id)
        model_details.append(detail)
    config = tier_service.get_tier_info(tier)
    return ModelsResponse(
        tier="app" if is_app else tier.value,
        tier_name=(APP_KEY_APPS[app_id_from_user(user_id)]["name"] if is_app and app_id_from_user(user_id) else config["name"]),
        model_count=len(models),
        models=models,
        model_details=model_details,
        active_models=list(models),
        verified_free_models=verified_free_models,
        backend="curated",
        upgrade_available=False,
        curated=True,
        app_id=app_id_from_user(user_id) if is_app else None,
    )


@router.get("/tier")
async def get_client_tier(
    authorization: str = Header(None, alias="Authorization"),
    x_user_id: str = Header(None, alias="X-User-ID")
):
    """
    Hole Tier-Info für den aktuellen User
    
    Headers (Priorität):
        1. Authorization: Bearer <JWT-Token>
        2. X-User-ID: User-Email
    """
    user_id, tier = get_user_and_tier_from_headers(authorization, x_user_id)
    info = tier_service.get_tier_info(tier)
    info["backend"] = (
        "ollama" if tier == UserTier.GUEST
        else "mixed-free" if tier == UserTier.REGISTERED
        else "mixed"
    )
    info["user_id"] = user_id  # Für Debug
    return info


@router.post("/analyze")
async def analyze_file(
    content: str,
    filename: str,
    action: str = "analyze",
    authorization: str = Header(None, alias="Authorization"),
    x_user_id: str = Header(None, alias="X-User-ID")
):
    """
    Datei-Analyse via KI

    Actions: analyze, bugs, optimize, summarize, document, security
    """
    user_id, tier = get_user_and_tier_from_headers(authorization, x_user_id)

    prompts = {
        "analyze": f"Analysiere diese Datei '{filename}' gründlich. Erkläre was sie tut, die Struktur und wichtige Teile:\n\n```\n{content[:8000]}\n```",
        "bugs": f"Finde Bugs, Fehler und potenzielle Probleme in '{filename}':\n\n```\n{content[:8000]}\n```",
        "optimize": f"Optimiere '{filename}'. Zeige verbesserten Code mit Erklärungen:\n\n```\n{content[:8000]}\n```",
        "summarize": f"Fasse '{filename}' kurz zusammen:\n\n```\n{content[:8000]}\n```",
        "document": f"Erstelle Dokumentation für '{filename}':\n\n```\n{content[:8000]}\n```",
        "security": f"Security-Check für '{filename}':\n\n```\n{content[:8000]}\n```",
    }

    prompt = prompts.get(action, prompts["analyze"])
    model = get_default_model(tier)
    messages = [{"role": "user", "content": prompt}]

    # The configured default is an Ollama ID for every tier.
    if model.startswith("ollama/"):
        result = await call_ollama(model, messages, allow_model_fallback=tier in (UserTier.PRO, UserTier.ENTERPRISE))
        backend = "ollama"
    else:
        if tier == UserTier.GUEST and not is_guest_free_model(model):
            raise HTTPException(403, "Model not entitled")
        if tier == UserTier.REGISTERED and not is_registered_free_model(model):
            raise HTTPException(403, "Model not entitled")
        result = await call_registered_model(model, messages)
        backend = model.split("/", 1)[0]

    response_text = result.get("choices", [{}])[0].get("message", {}).get("content", "")

    return {
        "action": action,
        "filename": filename,
        "model": model,
        "tier": tier.value,
        "backend": backend,
        "result": response_text
    }


@router.get("/ollama/status")
async def ollama_status():
    """Prüfe Ollama Backend Status"""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{OLLAMA_BASE_URL}/api/tags")
            if response.status_code == 200:
                data = response.json()
                models = [m["name"] for m in data.get("models", [])]
                return {
                    "status": "online",
                    "url": OLLAMA_BASE_URL,
                    "models_loaded": len(models),
                    "models": models[:20]  # Max 20 anzeigen
                }
    except Exception as e:
        logger.error(f"Ollama Status Check failed: {e}")

    return {
        "status": "offline",
        "url": OLLAMA_BASE_URL,
        "models_loaded": 0,
        "models": []
    }


# ========= MODEL AVAILABILITY ROUTES =========

@router.get("/models/availability")
async def get_model_availability(_admin: dict = Depends(require_admin)):
    """
    Zeige Model-Availability Status
    - Excluded Models (Quota/Rate-Limit)  
    - Provider Health
    """
    return await availability_service.run_health_check()


@router.post("/models/availability/reset/{model_id:path}")
async def reset_model_availability(model_id: str, _admin: dict = Depends(require_admin)):
    """Reset Availability-Status für ein Model (Admin)"""
    availability_service.reset_model(model_id)
    return {"reset": model_id, "status": "ok"}


@router.post("/models/availability/exclude")
async def exclude_model(model_id: str, reason: str = "manual", _admin: dict = Depends(require_admin)):
    """Manuell ein Model excluden (Admin)"""
    availability_service.add_exclusion(model_id, reason)
    return {"excluded": model_id, "reason": reason}


# ========= TOKEN MANAGEMENT ROUTES =========

@router.post("/tokens/reset/{user_id}")
async def reset_user_tokens(user_id: str, _admin: dict = Depends(require_admin)):
    """Reset Token-Usage für einen User (Admin)"""
    result = tier_service.reset_token_usage(user_id)
    return result


@router.get("/tokens/usage/{user_id}")
async def get_user_token_usage(user_id: str, _admin: dict = Depends(require_admin)):
    """Hole Token-Verbrauch für einen User"""
    return tier_service.get_token_usage(user_id)


@router.get("/tokens/usage")
async def get_current_user_token_usage(
    authorization: str = Header(None, alias="Authorization"),
    x_user_id: str = Header(None, alias="X-User-ID")
):
    """Hole eigenen Token-Verbrauch"""
    user_id, tier = get_user_and_tier_from_headers(authorization, x_user_id)
    return tier_service.get_token_usage(user_id)
