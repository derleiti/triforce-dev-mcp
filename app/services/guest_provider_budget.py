"""Opt-in public text inference. No provider call without a quota reservation."""
import os
import time
from fastapi import HTTPException

# One atomic reservation for all guest requests across workers sharing Redis.
# Reservations are never refunded, including on cancellation or upstream error.
_RESERVE = """
local minute = tonumber(redis.call('GET', KEYS[1]) or '0')
local day = tonumber(redis.call('GET', KEYS[2]) or '0')
if minute >= tonumber(ARGV[1]) or day >= tonumber(ARGV[2]) then return 0 end
redis.call('INCR', KEYS[1]); redis.call('EXPIRE', KEYS[1], 120)
redis.call('INCR', KEYS[2]); redis.call('EXPIRE', KEYS[2], 172800)
return 1
"""

def limits(provider):
    prefix = "TRIFORCE_GUEST_" + provider.upper()
    if os.getenv(prefix + "_ZERO_OVERAGE_CONFIRMED") != "1":
        return None
    if not os.getenv("TRIFORCE_GUEST_BUDGET_REDIS_URL"):
        return None
    try:
        rpm = int(os.getenv(prefix + "_RPM", "0"))
        daily = int(os.getenv(prefix + "_DAILY", "0"))
        if not 0 < rpm <= 20 or not 0 < daily <= 1000:
            return None
        return rpm, daily
    except ValueError:
        return None

def openrouter_allowed(model):
    if not limits("openrouter") or not os.getenv("OPENROUTER_API_KEY"):
        return False
    ids = {x.strip() for x in os.getenv("TRIFORCE_GUEST_OPENROUTER_MODEL_IDS", "").split(",")}
    if not model.startswith("openrouter/") or not model.endswith(":free") or model not in ids:
        return False
    from .model_registry import registry
    from .model_availability import availability_service
    row = next((r for r in registry._cache or [] if r.id == model), None)
    if not row or registry._cache_expiry <= time.time():
        return False
    return (row.provider == "openrouter" and "chat" in row.capabilities
            and row.free_status == "catalog_free" and availability_service.is_available(model))

async def reserve(provider, messages, max_tokens):
    config = limits(provider)
    if not config:
        raise HTTPException(403, "Public provider budget not configured")
    if not 1 <= max_tokens <= 4096 or any(not isinstance(m.get("content"), str) for m in messages):
        raise HTTPException(400, "Public provider accepts bounded text only")
    if sum(len(m["content"].encode("utf-8")) for m in messages) > 65536:
        raise HTTPException(400, "Public provider input too large")
    import redis.asyncio as redis
    client = None
    try:
        client = redis.from_url(os.environ["TRIFORCE_GUEST_BUDGET_REDIS_URL"],
                                socket_timeout=2, socket_connect_timeout=2)
        now = int(time.time())
        prefix = "triforce:public-free:v1:" + provider
        allowed = await client.eval(_RESERVE, 2, prefix + ":minute:" + str(now//60),
                                    prefix + ":day:" + str(now//86400), *config)
    except Exception:
        raise HTTPException(503, "Public provider budget unavailable") from None
    finally:
        if client is not None:
            try: await client.aclose()
            except Exception: pass
    if allowed != 1:
        raise HTTPException(429, "Public provider request budget exhausted")
