"""Public chat admission. Discovery, price eligibility and inference are independent."""
import asyncio
import json
import os
import time
from collections import defaultdict

import httpx

from . import model_capabilities as mc

HOUR = 3600
SCHEMA = 1
TASKS = ("dialogue", "storytelling", "gamemaster", "coding", "analysis",
         "translation", "summarization", "extraction", "structured_json", "planning")
CONFIG = (
    'Describe your own native abilities. Return only one JSON object with two arrays '
    'of exact labels. Include chat. Omit uncertain features and external tools. '
    'Use {"capabilities":[...],"tasks":[...]}. '
    'Allowed capabilities: ' + ','.join(mc.ALL_CAPABILITIES) +
    '. Allowed tasks: ' + ','.join(TASKS) + '. No other keys or prose.'
)
HEARTBEAT = "Reply only OK"


def next_hour(now):
    return (int(now) // HOUR + 1) * HOUR


def parse_profile(answer):
    """Treat all claims as untrusted search labels. Never store raw completions."""
    if not isinstance(answer, str) or len(answer) > 4096:
        return None
    text = answer.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != {"capabilities", "tasks"}:
        return None
    profile = {"schema": SCHEMA, "source": "self_report"}
    for key, allowed in (("capabilities", mc.ALL_CAPABILITIES), ("tasks", TASKS)):
        values = data[key]
        if not isinstance(values, list) or len(values) > len(allowed):
            return None
        if any(not isinstance(v, str) or v not in allowed for v in values):
            return None
        profile[key] = sorted(set(values))
    return profile if "chat" in profile["capabilities"] else None


def current_profile(rec):
    profile = rec.public_profile
    if not isinstance(profile, dict) or profile.get("schema") != SCHEMA:
        return False
    if set(profile) != {"schema", "source", "capabilities", "tasks"}:
        return False
    return (profile["source"] == "self_report" and isinstance(profile["capabilities"], list)
            and "chat" in profile["capabilities"] and isinstance(profile["tasks"], list)
            and all(c in mc.ALL_CAPABILITIES for c in profile["capabilities"])
            and all(t in TASKS for t in profile["tasks"]))


def project_profile(item, rec):
    """Identical category projection for the registry, scoped apps and WordPress."""
    profile = rec.public_profile
    verified = sorted(set(rec.verified_capabilities()) | {"chat"})
    categories = sorted(set(verified + profile["capabilities"] + profile["tasks"]))
    item.update(availability="ok", verified_capabilities=verified,
                reported_capabilities=list(profile["capabilities"]),
                categories=categories, last_verified_at=rec.heartbeat_at,
                last_checked_at=rec.heartbeat_at,
                public_profile={**profile, "configured_at": rec.configured_at,
                                "heartbeat_at": rec.heartbeat_at,
                                "next_heartbeat_at": next_hour(rec.heartbeat_at)})


def category_index(items):
    result = defaultdict(list)
    for item in items:
        if item.get("public_profile"):
            for label in item["categories"]:
                result[label].append(item["id"])
    return dict(result)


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
    from .model_registry import dedicated_contract
    if dedicated_contract(entry.id):
        return False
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
                and current_profile(rec) and rec.heartbeat_at >= rec.configured_at and approved(entry))


def check_result(prompt, data, state, detail, valid):
    """Only store controlled labels. Never retain prompts, completions or errors."""
    stage = "profile" if prompt == CONFIG else "heartbeat"
    code = 200 if state == mc.AVAIL_OK else None
    if state != mc.AVAIL_OK:
        head, _, label = detail.partition(" - ")
        if head.startswith("HTTP ") and head[5:].isdigit():
            code = int(head[5:])
            reason = label.replace(" ", "_")
        elif detail in ("timeout", "transport_error", "invalid response"):
            reason = detail.replace(" ", "_")
        else:
            reason = "unknown_error"
    else:
        choices = data.get("choices") if isinstance(data, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else {}
        finish = str(choice.get("finish_reason") if isinstance(choice, dict) else "").lower()
        msg = mc._message(data)
        if finish in ("length", "max_tokens"):
            reason = "output_limit"
        elif finish in ("content_filter", "safety", "blocklist", "prohibited_content") or msg.get("refusal"):
            reason = "blocked_output"
        elif finish == "error" or (isinstance(choice, dict) and choice.get("error")):
            reason = "embedded_error"
        elif msg.get("tool_calls"):
            reason = "unexpected_tools"
        elif not msg:
            reason = "invalid_response"
        elif not mc._message_text(msg).strip():
            reason = "reasoning_only" if mc._reasoning_text(msg) else "empty_output"
        else:
            reason = "ok" if valid else "invalid_" + stage
    return dict(stage=stage, http_status=code, reason=reason, checked_at=time.time())


def pending_heartbeat(rec, now):
    # A validated profile can outlive today's remaining request allowance.
    # A failed check clears configured_at, forcing both stages on recovery.
    return (not rec.heartbeat_ok and current_profile(rec)
            and rec.configured_at > rec.heartbeat_at and 0 <= now - rec.configured_at < 24 * HOUR)


async def refresh_public(models, store, mode, limit, *, candidates=True):
    """One serialized queue per provider. Every HTTP request reserves its own slot."""
    if mode == mc.MODE_OFF or limit <= 0:
        return {}
    if mode != mc.MODE_FREE and not mc.probe_total_daily_limit(mode):
        return {}
    now = time.time()
    queues = defaultdict(list)
    seen = set()
    started = set()
    for entry in models:
        if entry.id in seen:
            continue
        seen.add(entry.id)
        if mode == mc.MODE_AVAILABLE and entry.provider not in mc.available_probe_providers():
            continue
        if not approved(entry):
            continue
        rec = store.get(entry.id) or mc.CapabilityRecord(entry.id, entry.provider)
        if rec.heartbeat_at or rec.configured_at:
            started.add(entry.provider)
        # Compare wall-clock slots, not elapsed runtime. A 13:00:07 completion
        # must still qualify at 14:00:00. A restart cannot duplicate this hour.
        if rec.heartbeat_ok and current_profile(rec):
            if rec.heartbeat_at >= next_hour(now) - HOUR:
                continue
        elif pending_heartbeat(rec, now):
            pass  # Finish admission even between discovery slots.
        elif not rec.heartbeat_ok and rec.heartbeat_at:
            # Failed at 13:00 -> eligible at 15:00, even on an odd hour.
            if now < (int(rec.heartbeat_at) // HOUR + 2) * HOUR:
                continue
        elif not candidates:
            continue
        queues[entry.provider].append((rec, entry))
    prober = mc.ModelProber(store=store, mode=mode)
    counts = defaultdict(int)
    remaining = limit

    def priority(pair):
        rec, entry = pair
        # Finish a two-stage check even if the sweep allows just one request.
        # Otherwise rotate by last attempt across active and recovering IDs.
        return (not pending_heartbeat(rec, now), max(rec.heartbeat_at, rec.configured_at), entry.id)

    async def run(queue):
        nonlocal remaining
        provider = queue[0][1].provider
        # Bootstrap once, then spread the remaining provider allowance over
        # UTC slots. The store still enforces every hard limit per request.
        slots = 24 - (int(now) // HOUR) % 24
        available = mc.probe_daily_limit(provider, mode) - store.provider_usage_today(provider)
        share = max(1, available // slots) if provider in started else limit
        sent = 0
        for index, (rec, entry) in enumerate(queue):
            if sent >= share:
                counts["paced"] += len(queue) - index
                return
            cfg = mc.probe_config(provider, entry.id)
            if store.provider_in_cooldown(provider):
                counts["cooldown"] += len(queue) - index
                return
            if not cfg:
                counts["missing_config"] += 1
                continue
            model = mc._strip_provider(entry.id, provider)
            ready = (current_profile(rec) and rec.heartbeat_ok) or pending_heartbeat(rec, now)
            prompts = [HEARTBEAT] if ready else [CONFIG, HEARTBEAT]
            async with prober._sem, httpx.AsyncClient() as client:
                for prompt in prompts:
                    if remaining <= 0:
                        counts["cycle_limit"] += len(queue) - index
                        return
                    remaining -= 1
                    tokens = mc.probe_max_tokens(model, entry.capabilities, mode)
                    # Remember an observed truncation through re-profiling and restarts.
                    # Never increase the number of attempts or accept a partial reply.
                    extended = rec.public_check.get("extended_heartbeat") is True
                    if prompt == HEARTBEAT:
                        # Some reasoning APIs count hidden tokens against this limit.
                        reasoning = tokens >= 1024 and not mc.ollama_chat_options(model)
                        tokens = (512 if extended else 128) if reasoning else 8
                    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": tokens}
                    if provider == "nvidia" and model in {
                        "nvidia/nemotron-3.5-lightning-30b-a3b",
                        "nvidia/nemotron-3-ultra-550b-a55b",
                    }:
                        body["chat_template_kwargs"] = {"enable_thinking": False}
                        if prompt == CONFIG:
                            body["response_format"] = {"type": "json_object"}
                    data, state, detail = await prober._request(
                        client, provider, cfg, model, "/chat/completions", body)
                    if state == mc.AVAIL_UNKNOWN or detail == "provider cooldown":
                        # No HTTP request was made. Do not steal a sweep slot from
                        # a different provider whose daily budget is still open.
                        remaining += 1
                        counts["deferred"] += len(queue) - index
                        counts["cooldown" if detail == "provider cooldown" else "budget_blocked"] += len(queue) - index
                        return
                    counts["requests"] += 1
                    sent += 1
                    answer = mc._message_text(mc._message(data)).strip()
                    profile = parse_profile(answer) if prompt == CONFIG else None
                    ok = state == mc.AVAIL_OK and (
                        profile is not None if prompt == CONFIG else answer.upper() == "OK")
                    rec.public_check = check_result(prompt, data, state, detail, ok)
                    if extended or (prompt == HEARTBEAT and tokens == 128
                                    and rec.public_check["reason"] in ("output_limit", "reasoning_only")):
                        rec.public_check["extended_heartbeat"] = True
                    ok = rec.public_check["reason"] == "ok" and ok
                    if ok and prompt == CONFIG:
                        rec.public_profile = profile
                        rec.configured_at = time.time()
                        rec.heartbeat_ok = False
                        store.put(rec)
                        store.save()
                        continue
                    rec.heartbeat_at = time.time()
                    rec.heartbeat_ok = ok
                    rec.probed_at = rec.heartbeat_at
                    rec.availability = state if state != mc.AVAIL_OK or ok else mc.AVAIL_ERROR
                    rec.availability_detail = "" if ok else (
                        rec.public_check["stage"] + ": " + rec.public_check["reason"])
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
    ordered = sorted((sorted(q, key=priority) for q in queues.values()), key=lambda q: priority(q[0]))
    await asyncio.gather(*(run(q) for q in ordered))
    return dict(counts)


def operator_report(store):
    """Read-only snapshot. No discovery, no provider calls, no stored body excerpts."""
    from .model_registry import dedicated_contract
    for rec in sorted(store.all(), key=lambda r: r.model_id):
        contract = dedicated_contract(rec.model_id)
        row = dict(id=rec.model_id, provider=rec.provider,
                   verified=rec.verified_capabilities(),
                   last_heartbeat=rec.heartbeat_at, heartbeat_ok=rec.heartbeat_ok)
        if contract:
            row.update(stage="contract", reason="dedicated_endpoint", capability=contract[0],
                       verified=[v for v in row["verified"] if v == contract[0]], heartbeat_ok=False)
        elif rec.public_check:
            row.update(rec.public_check)
        else:
            detail = (rec.availability_detail or "").lower()
            reason = "unprobed" if not rec.probed_at else "unknown"
            if rec.probed_at:
                if detail.startswith("http ") and detail[5:8].isdigit():
                    code = int(detail[5:8])
                    row["http_status"] = code
                    reason = mc.classify_http_status(code, detail)[1].partition(" - ")[2].replace(" ", "_")
                    if code == 429:
                        reason = "limit_unspecified"
                elif detail.startswith(("readtimeout", "timeout")):
                    reason = "timeout"
                elif detail.startswith("empty"):
                    reason = "empty_output"
                elif detail.startswith("reasoning only"):
                    reason = "reasoning_only"
                elif rec.availability == mc.AVAIL_OK:
                    reason = "previous_ok"
            row.update(stage="historical", checked_at=rec.probed_at, reason=reason)
        yield row


if __name__ == "__main__":
    print(json.dumps(list(operator_report(mc.get_store())), indent=2))
