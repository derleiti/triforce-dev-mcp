"""Separate upstream cost evidence from TriForce subscription entitlement.

No credentials or provider requests here. Existing tier routing remains
compatible; explicit free_only requests fail closed. A quota declaration
requires an operator-confirmed no-overage account/project and expiry.
"""
from datetime import date, datetime, timezone
import os

VERSION = "2026-11-29.1"
GEMMA_ZERO = frozenset({
    "gemini/gemma-4-26b-a4b-it", "gemini/gemma-4-31b-it",
})
GEMINI_QUOTA = frozenset("gemini/" + m for m in (
    "gemini-3.8-flash", "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
))
GROQ_QUOTA = frozenset("groq/" + m for m in (
    "openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b",
))
CLOUDFLARE_QUOTA = frozenset("cloudflare/" + m for m in (
    "@cf/openai/gpt-oss-120b", "@cf/openai/gpt-oss-20b",
    "@cf/qwen/qwen3.8-27b", "@cf/google/gemma-4-26b-a4b-it",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/zai-org/glm-4.7-flash",
))
QUOTA_CANDIDATES = GEMINI_QUOTA | GROQ_QUOTA | CLOUDFLARE_QUOTA


def google_configured():
    from .google_genai import resolve_api_key
    return bool(resolve_api_key())


def quota_confirmed(model):
    """Exact IDs only, expiring operator attestation, not API key presence."""
    if model not in QUOTA_CANDIDATES:
        return False
    try:
        until = date.fromisoformat(os.environ.get("TRIFORCE_FREE_QUOTA_VALID_UNTIL", ""))
    except ValueError:
        return False
    today = datetime.now(timezone.utc).date()
    if not 0 <= (until - today).days <= 31:
        return False
    return model in {v.strip() for v in os.environ.get("TRIFORCE_FREE_QUOTA_MODEL_IDS", "").split(",") if v.strip()}


def google_free_model(model):
    return (model in GEMMA_ZERO or (model in GEMINI_QUOTA and quota_confirmed(model))) and google_configured()


def openrouter_free_id(model):
    return model.startswith("openrouter/") and (
        model.endswith(":free") or model == "openrouter/openrouter/free"
    )


def cost_basis(entry):
    model = entry.id
    provider = entry.provider
    if getattr(entry, "free_status", "unknown") == "paid":
        return "paid"
    if provider == "openrouter" and openrouter_free_id(model) and getattr(entry, "free_status", "unknown") == "catalog_free":
        return "zero-price-model"
    if provider == "gemini" and model in GEMMA_ZERO:
        return "zero-price-model"
    if provider == "ollama":
        from .user_tiers import LOCAL_OLLAMA_MODELS
        if model in LOCAL_OLLAMA_MODELS and getattr(entry, "free_status", "unknown") == "catalog_free":
            return "mesh-hosted"
        return "unconfirmed"
    if model in QUOTA_CANDIDATES:
        return "confirmed-free-quota" if quota_confirmed(model) else "quota-unconfirmed"
    if provider == "nvidia" and getattr(entry, "free_endpoint", False):
        return "development-endpoint"
    return "unconfirmed"


def strict_cost_allowed(entry):
    # Cloud quota claims are valid only while the explicit attestation is
    # current. NVIDIA development labels are never promoted by this rule.
    return cost_basis(entry) in {"zero-price-model", "mesh-hosted", "confirmed-free-quota"}
