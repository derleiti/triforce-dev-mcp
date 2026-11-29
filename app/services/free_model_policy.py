"""Central, fail-closed chat pricing and entitlement policy.

Discovery, successful execution, and account billing permission are distinct.
Never infer a free entitlement from an API key, a historical model name, or a
developer endpoint label. All account attestations are operator-owned.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .model_availability import availability_service
from .nvidia_public_access import is_public_free_nvidia_model

OPENROUTER_FREE_ROUTER_ID = "openrouter/openrouter/free"
PRICING_MAX_AGE_SECONDS = 15 * 60
FREE_TIERS = {"guest", "registered"}
# These providers have account-dependent plans. Exact IDs are required.
# Guest/registered provider scope deliberately matches the existing contract.
ACCOUNT_PROVIDERS = {
    "ollama": ("OLLAMA", (), {"guest", "registered"}),
    "mistral": ("MISTRAL", ("MISTRAL_API_KEY",), {"guest", "registered"}),
    "groq": ("GROQ", ("GROQ_API_KEY",), {"registered"}),
    "cerebras": ("CEREBRAS", ("CEREBRAS_API_KEY",), {"registered"}),
    "cloudflare": ("CLOUDFLARE", ("CLOUDFLARE_AI_WORKERS_API",), {"registered"}),
    "huggingface": ("HUGGINGFACE", ("HUGGINGFACE_API_KEY", "HF_TOKEN"), {"registered"}),
    "gemini": ("GEMINI", ("GOOGLE_AI_STUDIO_KEY", "GEMINI_API_KEY", "GOOGLE_GEMINI_KEY", "GOOGLE_API_KEY"), {"registered"}),
}
GEMINI_DOCUMENTED_FREE_TEXT_IDS = frozenset({
    "gemini/gemini-3.8-flash",
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.5-flash-lite",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-flash-lite",
    "gemini/gemma-4-26b-a4b-it",
    "gemini/gemma-4-31b-it",
})


def tier_name(tier: Any) -> str:
    return str(getattr(tier, "value", tier))


def _enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


def _account_attested(model_id: str, provider: str) -> bool:
    spec = ACCOUNT_PROVIDERS.get(provider)
    if not spec:
        return False
    prefix, keys, _ = spec
    ids = {i.strip() for i in os.getenv(f"TRIFORCE_{prefix}_FREE_MODEL_IDS", "").split(",") if i.strip()}
    if not _enabled(f"TRIFORCE_{prefix}_FREE_CONFIRMED") or model_id not in ids:
        return False
    if keys and not any(os.getenv(k) for k in keys):
        return False
    if provider == "cloudflare" and not os.getenv("CLOUDFLARE_ACCOUNT_ID"):
        return False
    if provider == "gemini" and model_id not in GEMINI_DOCUMENTED_FREE_TEXT_IDS:
        return False
    if provider == "ollama":
        # This attestation is only for the curated hosted IDs. Local placement
        # is handled independently and never needs a cloud account grant.
        from .user_tiers import OLLAMA_MODELS
        if model_id not in OLLAMA_MODELS:
            return False
    return True


def _zero_pricing(entry: Any) -> bool:
    pricing = getattr(entry, "pricing", None)
    checked = getattr(entry, "pricing_checked_at", None)
    if not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys():
        return False
    try:
        age = time.time() - float(checked)
        return (0 <= age <= PRICING_MAX_AGE_SECONDS
                and all(Decimal(str(v)).is_finite() and Decimal(str(v)) == 0
                        for v in pricing.values()))
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return False


def is_openrouter_free_id(model_id: str) -> bool:
    return (model_id == OPENROUTER_FREE_ROUTER_ID
            or (model_id.startswith("openrouter/") and model_id.endswith(":free")))


@dataclass(frozen=True)
class FreeDecision:
    pricing_status: str
    pricing_source: str | None
    pricing_checked_at: float | None
    free_tier_verified: bool
    entitlement_verified: bool
    quota_status: str
    availability: str
    availability_source: str
    retry_after: str | None
    compute_scope: str
    eligible_for_tier: bool
    routable: bool

    def metadata(self) -> dict:
        # Legacy free_status remains untouched in registry serialization.
        # free_badge means confirmed price and permitted use, never a promise
        # that an upstream request will succeed or have remaining quota.
        from dataclasses import asdict
        result = asdict(self)
        result["free_badge"] = bool(
            self.free_tier_verified and self.entitlement_verified
            and self.eligible_for_tier and self.routable
        )
        return result


def evaluate(entry: Any, tier: Any, *, runtime: dict | None = None) -> FreeDecision:
    name = str(entry.id)
    provider = str(entry.provider)
    tier = tier_name(tier)
    from .user_tiers import LOCAL_OLLAMA_MODELS
    local = provider == "ollama" and name in LOCAL_OLLAMA_MODELS
    state = (runtime if runtime is not None else availability_service.get_all_status()).get(name, {})
    usable = availability_service.is_available(name)
    # An expired retry window permits a new request; it is not proof of health.
    active_error = bool(state and state.get("available") is False and not usable)
    availability = getattr(entry, "availability", "unknown")
    availability_source = getattr(entry, "capability_source", "registry")
    quota = "not_applicable" if local else "unknown"
    if state.get("status") == "available" and state.get("available") is True:
        availability, availability_source = "ok", "runtime"
    elif active_error:
        availability, availability_source = state.get("status", "error"), "runtime"
        if availability in {"quota_exhausted", "rate_limited"}:
            quota = availability
    elif state and state.get("status") != "available":
        availability, availability_source = "unknown", "retry_window_elapsed"
    elif availability in {"quota_exceeded", "quota_exhausted", "rate_limited"}:
        quota = "quota_exhausted" if availability != "rate_limited" else "rate_limited"

    status, source, checked, verified, entitlement = "unknown", None, None, False, False
    scopes: set[str] = set()
    if not name.startswith(provider + "/"):
        return FreeDecision(status, source, checked, False, False, quota, availability,
                            availability_source, None, "unknown", False, False)
    if local:
        status, source, verified, entitlement = "local", "local_inventory", True, True
        scopes = {"registered"}
        usable = usable and availability == "ok"
    elif getattr(entry, "free_status", "") == "paid":
        status = "paid"
        source = "provider_catalog"
        checked = getattr(entry, "pricing_checked_at", None)
    elif provider == "openrouter" and is_openrouter_free_id(name):
        source = "openrouter_models_api"
        checked = getattr(entry, "pricing_checked_at", None)
        verified = getattr(entry, "free_status", "") == "catalog_free" and _zero_pricing(entry)
        if verified:
            status = "free_quota"
            entitlement = bool(os.getenv("OPENROUTER_API_KEY"))
        scopes = {"registered", "guest"} if _enabled("TRIFORCE_OPENROUTER_GUEST_ENABLED") else {"registered"}
    elif provider == "nvidia":
        if getattr(entry, "free_endpoint", False):
            status, source = "free_development", "nvidia_build"
        entitlement = bool(os.getenv("NVIDIA_API_KEY")) and is_public_free_nvidia_model(name)
        if entitlement:
            status, verified, source = "free_quota", True, "operator_public_entitlement"
        scopes = {"guest", "registered"}
    elif provider in ACCOUNT_PROVIDERS:
        entitlement = _account_attested(name, provider)
        if entitlement:
            status, verified, source = "free_quota", True, "operator_account_attestation"
        scopes = ACCOUNT_PROVIDERS[provider][2]

    chat = "chat" in (getattr(entry, "capabilities", None) or ())
    # Pro/Enterprise permissions are not modified by the free policy.
    free_eligible = chat and verified and entitlement and tier in scopes
    eligible = free_eligible if tier in FREE_TIERS else chat
    # Known terminal errors are not dispatchable, even if the price is zero.
    bad = availability in {"unauthorised", "unauthorized", "not_found", "error",
                           "api_error", "quota_exceeded", "quota_exhausted", "rate_limited"}
    routable = bool(eligible and usable and not bad)
    return FreeDecision(
        status, source, checked, verified, entitlement, quota, availability,
        availability_source, state.get("retry_after") if active_error else None,
        "local" if local else "cloud", eligible, routable,
    )


def free_model_ids(entries: list, tier: Any) -> list[str]:
    runtime = availability_service.get_all_status()
    return [entry.id for entry in entries if evaluate(entry, tier, runtime=runtime).routable]


def cached_model_allowed(model_id: str, tier: Any) -> bool:
    from .model_registry import registry
    entry = next((m for m in (registry._cache or ()) if m.id == model_id), None)
    return bool(entry and evaluate(entry, tier).routable)
