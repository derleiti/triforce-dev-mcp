"""Public chat admission. Discovery, price eligibility and inference are independent."""
import asyncio
import json
import os
import time
from collections import defaultdict

import httpx

from . import model_capabilities as mc

RETRY = 2 * 3600
CONFIG = 'Return only this JSON object, without markdown: {"chat":true}'
HEARTBEAT = "Reply with exactly: OK"


# Officially documented text-generation Free Tier models (2026-12-16).
# https://ai.google.dev/gemini-api/docs/pricing
# A free price column is not proof that our key's project uses the Free Tier.
# Operators must explicitly attest that every configured Gemini credential
# used by the adapter has no billable overage before granting these IDs.
GEMINI_DOCUMENTED_FREE_TEXT_IDS = frozenset({
    "gemini/gemini-4-hydrogen",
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
            and any(os.getenv(k) for k in ("GEMINI_API_KEY", "GOOGLE_AI_STUDIO_KEY", "GOOGLE_GEMINI_KEY")))


def approved(entry):
    mid, provider = entry.id, entry.provider
    if not mid.startswith(provider + "/") or len(mid) > 250 or entry.free_status == "paid":
        return False
    if "chat" not in entry.capabilities:
        return False
    if provider in ("ollama", "openrouter"):
        return mc.confirmed_free_probe(entry)
    if provider == "nvidia":
        from .nvidia_public_access import public_endpoint_enabled
        return public_endpoint_enabled(mid) and entry.free_endpoint
    if provider == "gemini":
        return is_confirmed_free_gemini(mid)
    # A probe allowance alone is not public serving permission.
    return (provider in {"mistral", "groq", "cloudflare", "cerebras"}
            and mc.confirmed_free_probe(entry)
            and mid in {s.strip() for s in os.getenv("PUBLIC_FREE_MODEL_IDS", "").split(",")})


def active(entry, store):
    rec = store.get(entry.id)
    return bool(rec and getattr(rec, "configured_at", 0) and rec.heartbeat_ok
                and rec.heartbeat_at >= rec.configured_at and approved(entry))


def valid_config(answer):
    try:
        data = json.loads(answer)
        return isinstance(data, dict) and data.get("chat") is True
    except (ValueError, TypeError):
        return False


async def refresh_public(models, store, mode, limit):
    """One serialized queue per provider. Every HTTP request reserves its own slot."""
    if mode == mc.MODE_OFF or limit <= 0:
        return {}
    if mode != mc.MODE_FREE and not mc.probe_total_daily_limit(mode):
        return {}
    now = time.time()
    queues = defaultdict(list)
    seen = set()
    for entry in models:
        if entry.id in seen:
            continue
        seen.add(entry.id)
        if mode == mc.MODE_AVAILABLE and entry.provider not in mc.available_probe_providers():
            continue
        if not approved(entry) or store.provider_in_cooldown(entry.provider):
            continue
        rec = store.get(entry.id) or mc.CapabilityRecord(entry.id, entry.provider)
        if rec.heartbeat_at and now - rec.heartbeat_at < RETRY:
            continue
        queues[entry.provider].append((rec, entry))
    prober = mc.ModelProber(store=store, mode=mode)
    counts = defaultdict(int)
    remaining = limit

    async def run(queue):
        nonlocal remaining
        # Rotate by last attempt. A broken or very large provider cannot monopolize slots.
        for rec, entry in sorted(queue, key=lambda pair: pair[0].heartbeat_at):
            provider = entry.provider
            cfg = mc.probe_config(provider, entry.id)
            if not cfg or store.provider_in_cooldown(provider):
                continue
            model = mc._strip_provider(entry.id, provider)
            pending = rec.configured_at > rec.heartbeat_at and now - rec.configured_at < RETRY
            prompts = [HEARTBEAT] if rec.heartbeat_ok or pending else [CONFIG, HEARTBEAT]
            async with prober._sem, httpx.AsyncClient() as client:
                for prompt in prompts:
                    if remaining <= 0:
                        return
                    remaining -= 1
                    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": mc.probe_max_tokens(model, entry.capabilities, mode)}
                    data, state, detail = await prober._request(
                        client, provider, cfg, model, "/chat/completions", body)
                    if state == mc.AVAIL_UNKNOWN or detail == "provider cooldown":
                        counts["deferred"] += 1
                        return
                    counts["requests"] += 1
                    answer = mc._message_text(mc._message(data)).strip()
                    ok = state == mc.AVAIL_OK and (
                        valid_config(answer) if prompt == CONFIG else answer.upper() == "OK")
                    if ok and prompt == CONFIG:
                        rec.configured_at = time.time()
                        store.put(rec)
                        store.save()
                        continue
                    rec.heartbeat_at = time.time()
                    rec.heartbeat_ok = ok
                    rec.probed_at = rec.heartbeat_at
                    rec.availability = state if state != mc.AVAIL_OK or ok else mc.AVAIL_ERROR
                    rec.availability_detail = "" if ok else (
                        ("configuration" if prompt == CONFIG else "heartbeat") +
                        ": " + (detail.split(" - ")[0][:40] if state != mc.AVAIL_OK else "invalid output"))
                    if ok:
                        rec.verified_at["chat"] = rec.probed_at
                        rec.capabilities = sorted(set(entry.capabilities) | {"chat"})
                        rec.source = "probed"
                    else:
                        rec.configured_at = 0
                        rec.verified_at.pop("chat", None)
                    counts["healthy" if ok else "failed"] += 1
                    store.put(rec)
                    store.save()
                    break
            await asyncio.sleep(0)

    # Start with the provider that has waited longest when the cycle cap is small.
    ordered = sorted(queues.values(), key=lambda q: min(
        max(rec.heartbeat_at, rec.configured_at) for rec, _ in q))
    await asyncio.gather(*(run(q) for q in ordered))
    return dict(counts)
