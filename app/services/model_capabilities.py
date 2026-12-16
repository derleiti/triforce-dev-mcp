"""Capability intelligence for the TriForce model registry.

Three stages, cheapest first:

1. declared  - read capabilities the provider already publishes
               (OpenRouter modalities, Gemini supportedGenerationMethods,
               Cloudflare task types, HuggingFace pipeline tags). Free.
2. probed    - actually talk to the model with a minimal request when the
               provider publishes nothing useful. Costs tokens, so it is
               gated by CAPABILITY_PROBE_MODE and expires with its verification TTL.
3. availability - track whether a model answers, is out of quota, is
               unauthorised or gone, so callers never offer a dead model.

Results live in a JSON store on disk and survive restarts. A model is only
re-probed when its evidence expires or when the operator forces it.
"""
from __future__ import annotations

import asyncio
import base64
import math
import re
import secrets
import struct
import zlib
import json
import logging
import os
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from app.paths import TRISTAR_DIR
from typing import Any, Dict, Iterable, List, Optional, Set

import httpx

logger = logging.getLogger("ailinux.model_capabilities")

STORE_PATH = Path(os.getenv("CAPABILITY_STORE_PATH", str(TRISTAR_DIR / "model_capabilities.json")))
STORE_VERSION = 1

# ── Capability vocabulary ────────────────────────────────────────────────────
CHAT = "chat"
VISION = "vision"
IMAGE_GEN = "image_gen"
VIDEO_GEN = "video_gen"
AUDIO_IN = "audio_in"
AUDIO_OUT = "audio_out"
VIDEO_IN = "video_in"
SPEECH_TO_TEXT = "speech_to_text"
TEXT_TO_SPEECH = "text_to_speech"
OCR = "ocr"
EMBEDDING = "embedding"
TOOLS = "tools"
REASONING = "reasoning"
CODE = "code"
MODERATION = "moderation"

ALL_CAPABILITIES = (
    CHAT, VISION, IMAGE_GEN, VIDEO_GEN, AUDIO_IN, AUDIO_OUT,
    OCR, EMBEDDING, TOOLS, REASONING, CODE, MODERATION, VIDEO_IN,
    SPEECH_TO_TEXT, TEXT_TO_SPEECH,
)

def compatible_capabilities(values: Iterable[str]) -> List[str]:
    caps = set(values)
    if caps & {"audio_in", "audio_out", "speech_to_text", "text_to_speech"}:
        caps.add("audio")
    if caps & {"tools", "function_calling"}:
        caps.update(("tools", "function_calling"))
    return sorted(caps)


def confirmed_free_probe(model) -> bool:
    """Price/allowance evidence, not public-serving permission."""
    mid, provider = model.id, model.provider
    status = getattr(model, "free_status", "unknown")
    if status == "paid":
        return False
    if provider == "openrouter":
        return mid.endswith(":free") and status == "catalog_free"
    if provider == "ollama":
        from .ollama_node_router import LOCAL_OLLAMA_PLACEMENT
        return mid.removeprefix("ollama/") in LOCAL_OLLAMA_PLACEMENT and status == "catalog_free"
    if os.getenv("CAPABILITY_FREE_PROBE_CONFIRMED", "").lower() not in {"1", "true", "yes"}:
        return False
    return mid in {x.strip() for x in os.getenv("CAPABILITY_FREE_PROBE_MODEL_IDS", "").split(",") if x.strip()}


# ── Availability states ──────────────────────────────────────────────────────
AVAIL_OK = "ok"                  # answered successfully
AVAIL_QUOTA = "quota_exceeded"   # credits/quota exhausted - stays broken until topped up
AVAIL_RATE_LIMITED = "rate_limited"  # temporary 429 - worth retrying later
AVAIL_UNAUTHORISED = "unauthorised"  # 401 / 403
AVAIL_MISSING = "not_found"      # 404 - model no longer exists
AVAIL_ERROR = "error"            # 5xx / network
AVAIL_UNKNOWN = "unknown"        # never checked or evidence expired

# Discovery timestamps are not inference evidence. Expiry makes a model
# eligible for a retry, never automatically healthy.
HEALTH_TTL_SECONDS = {
    AVAIL_OK: 24 * 3600,
    AVAIL_QUOTA: 3600,
    AVAIL_RATE_LIMITED: 300,
    AVAIL_UNAUTHORISED: 3600,
    AVAIL_MISSING: 3600,
    AVAIL_ERROR: 300,
}


# ── Probe modes ──────────────────────────────────────────────────────────────
MODE_OFF = "off"           # never probe, declared metadata only
MODE_DECLARED = "declared"  # alias of off, clearer name
MODE_FREE = "free"         # probe only providers that do not bill per token
MODE_FULL = "full"         # legacy explicit broad probe mode
MODE_AVAILABLE = "available"  # bounded probes of selected account providers

def available_probe_providers() -> Set[str]:
    configured = {p.strip().lower() for p in os.getenv("CAPABILITY_AVAILABLE_PROVIDERS", "").split(",") if p.strip()}
    # "available" is the operator's explicit opt-in to bounded account probes.
    # Without a narrower list it covers every provider with a probe endpoint;
    # probe_config() still drops providers without credentials.
    return configured or set(PROBE_ENDPOINTS)

def probe_daily_limit(provider: str, mode: str) -> int:
    if mode == MODE_FREE:
        return 8 if provider == "openrouter" else 12
    try:
        return max(0, min(128, int(os.getenv("CAPABILITY_AVAILABLE_DAILY_LIMIT", "48"))))
    except ValueError:
        return 48

def probe_total_daily_limit(mode: str) -> int:
    if mode == MODE_FREE:
        return 0
    try:
        return max(0, min(2048, int(os.getenv("CAPABILITY_AVAILABLE_TOTAL_DAILY_LIMIT", "512"))))
    except ValueError:
        return 512

# Providers that do not bill per request (free tiers / local).
FREE_PROVIDERS: Set[str] = {
    "ollama", "groq", "cerebras", "cloudflare", "gemini",
    "huggingface", "nvidia", "github",
}

# Providers whose catalogue already carries machine-readable capabilities.
DECLARATIVE_PROVIDERS: Set[str] = {
    "openrouter", "gemini", "cloudflare", "huggingface",
}


def probe_mode() -> str:
    raw = (os.getenv("CAPABILITY_PROBE_MODE") or MODE_FREE).strip().lower()
    if raw in (MODE_OFF, MODE_DECLARED):
        return MODE_OFF
    if raw in (MODE_FREE, MODE_FULL, MODE_AVAILABLE):
        return raw
    logger.warning("Unknown CAPABILITY_PROBE_MODE %r, falling back to %s", raw, MODE_FREE)
    return MODE_FREE


def provider_is_probeable(provider: str, mode: Optional[str] = None) -> bool:
    mode = mode or probe_mode()
    if mode == MODE_OFF:
        return False
    if mode == MODE_FULL:
        return True
    if mode == MODE_AVAILABLE:
        return provider in available_probe_providers()
    # A free-tier account is not proof of zero-cost inference.
    # Only local Ollama is safe to probe automatically without billing approval.
    return provider == "ollama"


@dataclass
class CapabilityRecord:
    """What we know about one model, and how we learned it."""
    model_id: str
    provider: str = ""
    capabilities: List[str] = field(default_factory=list)
    source: str = "heuristic"        # declared | probed | heuristic
    availability: str = AVAIL_UNKNOWN
    availability_detail: str = ""
    context_length: Optional[int] = None
    checked_at: float = 0.0
    probed_at: float = 0.0
    runtime_at: float = 0.0
    runtime_availability: str = AVAIL_UNKNOWN
    runtime_retry_until: float = 0.0
    verified_at: Dict[str, float] = field(default_factory=dict)
    reported_capabilities: List[str] = field(default_factory=list)
    reported_at: float = 0.0
    # Measured role profile (model_profiles.py); {} = not checked yet.
    profile: Dict[str, Any] = field(default_factory=dict)

    def verified_capabilities(self, now: float | None = None) -> List[str]:
        now = time.time() if now is None else now
        return sorted(cap for cap, stamp in self.verified_at.items()
                      if cap in ALL_CAPABILITIES and 0 <= now - stamp < 24 * 3600)

    def effective_availability(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if self.runtime_at and self.runtime_at >= self.probed_at:
            state, observed_at = self.runtime_availability, self.runtime_at
            if state != AVAIL_OK:
                return state if now < self.runtime_retry_until else AVAIL_UNKNOWN
        else:
            state, observed_at = self.availability, self.probed_at
        ttl = HEALTH_TTL_SECONDS.get(state, 0)
        if observed_at > 0 and 0 <= now - observed_at < ttl:
            return state
        return AVAIL_UNKNOWN

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CapabilityRecord":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def usable(self) -> bool:
        return self.effective_availability() == AVAIL_OK


class CapabilityStore:
    """Persistent JSON store, keyed by model id."""

    def __init__(self, path: Path = STORE_PATH) -> None:
        self.path = path
        self._records: Dict[str, CapabilityRecord] = {}
        self._dirty = False
        self._probe_budget: Dict[str, Any] = {}
        self._provider_cooldowns: Dict[str, float] = {}
        self._lock = asyncio.Lock()
        self.load()

    # ── persistence ──────────────────────────────────────────────────────
    def load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                logger.warning("Capability store is not an object, starting fresh")
                return
            if raw.get("version") != STORE_VERSION:
                # Defensive migration: old records keep every known field;
                # new fields (profile) default to not_checked. Never drop
                # evidence because the schema grew.
                logger.info("Migrating capability store v%s -> v%s",
                            raw.get("version"), STORE_VERSION)
            self._probe_budget = raw.get("probe_budget") or {}
            self._provider_cooldowns = raw.get("provider_cooldowns") or {}
            for mid, data in (raw.get("models") or {}).items():
                self._records[mid] = CapabilityRecord.from_dict(data)
            logger.info("Loaded %d capability records", len(self._records))
        except Exception as exc:
            logger.warning("Could not load capability store: %s", exc)

    def save(self) -> None:
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": STORE_VERSION,
                "saved_at": time.time(),
                "models": {m: r.to_dict() for m, r in self._records.items()},
                "probe_budget": self._probe_budget,
                "provider_cooldowns": self._provider_cooldowns,
            }
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=1, sort_keys=True))
            tmp.replace(self.path)
            self._dirty = False
            logger.info("Saved %d capability records", len(self._records))
        except Exception as exc:
            logger.warning("Could not save capability store: %s", exc)

    # ── access ───────────────────────────────────────────────────────────
    def get(self, model_id: str) -> Optional[CapabilityRecord]:
        return self._records.get(model_id)

    def put(self, record: CapabilityRecord) -> None:
        self._records[record.model_id] = record
        self._dirty = True

    def all(self) -> List[CapabilityRecord]:
        return list(self._records.values())

    def needs_probe(self, model_id: str) -> bool:
        rec = self._records.get(model_id)
        return rec is None or rec.effective_availability() == AVAIL_UNKNOWN or (
            rec.effective_availability() == AVAIL_OK and
            (not rec.probed_at or time.time() - rec.probed_at >= 24 * 3600))

    def provider_in_cooldown(self, provider: str) -> bool:
        return time.time() < self._provider_cooldowns.get(provider, 0)

    def defer_provider(self, provider: str, seconds: float) -> None:
        self._provider_cooldowns[provider] = max(
            self._provider_cooldowns.get(provider, 0), time.time() + seconds)
        self._dirty = True
        self.save()

    def reserve_probe(self, provider: str, limit: int, *, total_limit: int = 0) -> bool:
        """Reserve before sending; failed requests also consume the budget."""
        if self.provider_in_cooldown(provider):
            return False
        day = time.strftime("%Y-%m-%d", time.gmtime())
        budget = self._probe_budget.get(provider, {})
        used = int(budget.get("used", 0)) if budget.get("day") == day else 0
        if used >= limit:
            return False
        if total_limit and sum(int(v.get("used", 0)) for v in self._probe_budget.values()
                               if v.get("day") == day) >= total_limit:
            return False
        self._probe_budget[provider] = {"day": day, "used": used + 1}
        self._dirty = True
        self.save()
        # If persistence failed, do not spend a non-recoverable allowance.
        return not self._dirty

    def record_runtime(self, model_id: str, state: str, *, retry_seconds: float = 0, verify_chat: bool = True) -> None:
        """Record actual execution separately from capability/entitlement probes."""
        record = self.get(model_id) or CapabilityRecord(
            model_id=model_id, provider=model_id.split("/", 1)[0])
        now = time.time()
        # Avoid rewriting a large JSON catalog on every successful token
        # request. Negative transitions are always persisted immediately.
        if (state == AVAIL_OK and record.runtime_availability == AVAIL_OK
                and record.runtime_at >= record.probed_at and now - record.runtime_at < 60):
            return
        record.runtime_at = now
        record.runtime_availability = state
        if state == AVAIL_OK and verify_chat:
            record.verified_at[CHAT] = now
            if CHAT not in record.capabilities:
                record.capabilities = sorted(set(record.capabilities) | {CHAT})
        record.runtime_retry_until = record.runtime_at + max(0, retry_seconds)
        self.put(record)
        self.save()

    def clear_runtime(self, model_id: str) -> None:
        record = self.get(model_id)
        if record:
            record.runtime_at = 0.0
            record.runtime_availability = AVAIL_UNKNOWN
            record.runtime_retry_until = 0.0
            self.put(record)
            self.save()

    def by_capability(self, capability: str, usable_only: bool = True) -> List[str]:
        return sorted(
            r.model_id for r in self._records.values()
            if capability in r.capabilities and (r.usable or not usable_only)
        )

    def index(self, usable_only: bool = True) -> Dict[str, List[str]]:
        """Inverted index: capability -> model ids."""
        out: Dict[str, List[str]] = {c: [] for c in ALL_CAPABILITIES}
        for rec in self._records.values():
            if usable_only and not rec.usable:
                continue
            for cap in rec.capabilities:
                out.setdefault(cap, []).append(rec.model_id)
        return {k: sorted(v) for k, v in out.items()}

    def stats(self) -> Dict[str, Any]:
        by_source: Dict[str, int] = {}
        by_avail: Dict[str, int] = {}
        for r in self._records.values():
            by_source[r.source] = by_source.get(r.source, 0) + 1
            state = r.effective_availability()
            by_avail[state] = by_avail.get(state, 0) + 1
        return {
            "total": len(self._records),
            "by_source": by_source,
            "by_availability": by_avail,
            "probe_mode": probe_mode(),
        }


# ── Stage 1: declared metadata ───────────────────────────────────────────────
def capabilities_from_openrouter(entry: Dict[str, Any]) -> List[str]:
    """OpenRouter publishes modalities and supported parameters outright."""
    arch = entry.get("architecture") or {}
    inputs = {m.lower() for m in (arch.get("input_modalities") or [])}
    outputs = {m.lower() for m in (arch.get("output_modalities") or [])}
    params = {p.lower() for p in (entry.get("supported_parameters") or [])}

    caps: Set[str] = set()
    if "text" in outputs:
        caps.add(CHAT)
    if "image" in inputs:
        caps.add(VISION)
    if "image" in outputs:
        caps.add(IMAGE_GEN)
    if "audio" in inputs:
        caps.add(AUDIO_IN)
    if "audio" in outputs:
        caps.add(AUDIO_OUT)
    if "video" in inputs:
        caps.add(VIDEO_IN)
    if "video" in outputs:
        caps.add(VIDEO_GEN)
    if "embeddings" in outputs or "embedding" in outputs:
        caps.add(EMBEDDING)
        caps.discard(CHAT)
    if "tools" in params or "tool_choice" in params:
        caps.add(TOOLS)
    if "reasoning" in params or "include_reasoning" in params:
        caps.add(REASONING)
    if "file" in inputs:
        caps.add(OCR)
    return sorted(caps)


def capabilities_from_gemini(supported_methods: Iterable[str]) -> List[str]:
    """Gemini publishes supportedGenerationMethods per model."""
    methods = {m.lower() for m in (supported_methods or [])}
    caps: Set[str] = set()
    if "generatecontent" in methods or "streamgeneratecontent" in methods:
        caps.add(CHAT)
    if "embedcontent" in methods or "batchembedcontents" in methods:
        caps.add(EMBEDDING)
        caps.discard(CHAT)
    if "predict" in methods:
        caps.add(IMAGE_GEN)
    if "predictlongrunning" in methods:
        caps.add(VIDEO_GEN)
    # Counting tokens does not imply support for function calling.
    return sorted(caps)


def capabilities_from_huggingface(pipeline_tag: str) -> List[str]:
    """HuggingFace exposes a single pipeline_tag that maps cleanly."""
    tag = (pipeline_tag or "").lower()
    mapping = {
        "text-generation": [CHAT],
        "text2text-generation": [CHAT],
        "conversational": [CHAT],
        "image-text-to-text": [CHAT, VISION],
        "visual-question-answering": [VISION],
        "image-to-text": [VISION, OCR],
        "text-to-image": [IMAGE_GEN],
        "text-to-video": [VIDEO_GEN],
        "image-to-image": [IMAGE_GEN],
        "automatic-speech-recognition": [AUDIO_IN, SPEECH_TO_TEXT],
        "text-to-speech": [AUDIO_OUT, TEXT_TO_SPEECH],
        "text-to-audio": [AUDIO_OUT],
        "feature-extraction": [EMBEDDING],
        "sentence-similarity": [EMBEDDING],
        "text-classification": [MODERATION],
    }
    return sorted(mapping.get(tag, []))


# Substrings that mark an exhausted balance rather than a passing rate limit.
QUOTA_MARKERS = (
    "insufficient_quota", "credit_balance_exhausted", "no credits remaining",
    "credit balance is too low", "credit balance", "billing",
    "exceeded your current quota", "payment required", "quota_exceeded",
    "out of credits", "plans & billing",
)


def classify_http_status(status: int, body: str = "") -> tuple[str, str]:
    """Map an HTTP status (and error body) onto an availability state.

    429 is deliberately split: an exhausted credit balance stays broken
    until someone tops it up, while a plain rate limit clears by itself.
    Treating both the same would either hide a dead provider or retire a
    healthy one.
    """
    text = (body or "").lower()
    if status in (200, 201):
        return AVAIL_OK, ""
    if status in (401, 403):
        return AVAIL_UNAUTHORISED, f"HTTP {status}"
    if status == 404:
        return AVAIL_MISSING, "HTTP 404 - model not offered by provider"
    if status == 402:
        return AVAIL_QUOTA, "HTTP 402 payment required"
    if status == 429:
        if any(marker in text for marker in QUOTA_MARKERS):
            return AVAIL_QUOTA, "HTTP 429 - credit balance or quota exhausted"
        return AVAIL_RATE_LIMITED, "HTTP 429 - rate limited, retry later"
    if status >= 500:
        return AVAIL_ERROR, f"HTTP {status} - provider side error"
    if 400 <= status < 500 and any(marker in text for marker in QUOTA_MARKERS):
        # Anthropic answers an exhausted balance with 400, not 402/429.
        return AVAIL_QUOTA, f"HTTP {status} - credit balance or quota exhausted"
    return AVAIL_ERROR, f"HTTP {status}"


# ── Stage 2: empirical probing ───────────────────────────────────────────────
# Endpoints verified against the discovery code already in this repo.
# "style" selects the request shape: openai-compatible or anthropic messages.
PROBE_ENDPOINTS: Dict[str, Dict[str, Any]] = {
    "openai":    {"base": "https://api.openai.com/v1",        "env": "OPENAI_API_KEY",    "style": "openai"},
    "groq":      {"base": "https://api.groq.com/openai/v1",   "env": "GROQ_API_KEY",      "style": "openai"},
    "cerebras":  {"base": "https://api.cerebras.ai/v1",       "env": "CEREBRAS_API_KEY",  "style": "openai"},
    "nvidia":    {"base": "https://integrate.api.nvidia.com/v1", "env": "NVIDIA_API_KEY", "style": "openai"},
    "mistral":   {"base": "https://api.mistral.ai/v1",        "env": "MISTRAL_API_KEY",   "style": "openai"},
    "kimi":      {"base": "https://api.moonshot.ai/v1",       "env": "KIMI_API_KEY",      "style": "openai"},
    "openrouter": {"base": "https://openrouter.ai/api/v1", "env": "OPENROUTER_API_KEY", "style": "openai"},
    "ollama":    {"base": "http://localhost:11434/v1",        "env": "",                  "style": "openai"},
    "anthropic": {"base": "https://api.anthropic.com/v1",     "env": "ANTHROPIC_API_KEY", "style": "anthropic"},
    "gemini": {"base": "https://generativelanguage.googleapis.com/v1beta", "env": "GOOGLE_AI_STUDIO_KEY", "style": "gemini"},
    "cloudflare": {"base": "https://api.cloudflare.com/client/v4", "env": "CLOUDFLARE_AI_WORKERS_API", "style": "openai"},
    "huggingface": {"base": "https://router.huggingface.co/v1", "env": "HUGGINGFACE_API_KEY", "style": "openai"},
    "together": {"base": "https://api.together.xyz/v1", "env": "TOGETHER_API_KEY", "style": "openai"},
    "fireworks": {"base": "https://api.fireworks.ai/inference/v1", "env": "FIREWORKS_API_KEY", "style": "openai"},
}

def probe_config(provider: str, model_id: str) -> dict | None:
    base = PROBE_ENDPOINTS.get(provider)
    if base is None:
        return None
    cfg = dict(base)
    env = cfg["env"]
    cfg["key"] = os.getenv(env, "") if env else ""
    if provider == "gemini":
        from .google_genai import resolve_api_key
        cfg["key"] = resolve_api_key() or ""
    elif provider == "huggingface":
        cfg["key"] = cfg["key"] or os.getenv("HF_TOKEN", "")
    elif provider == "cloudflare":
        account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
        if not account:
            return None
        cfg["base"] += f"/accounts/{account}/ai/v1"
    elif provider == "ollama":
        from .ollama_node_router import ollama_candidates
        candidates = ollama_candidates(model_id)
        if not candidates:
            return None
        cfg.update(base=candidates[0].base_url, style="ollama")
    else:
        cfg["base"] = os.getenv(provider.upper() + "_BASE_URL") or cfg["base"]
    return cfg if not env or cfg["key"] else None


def _strip_provider(model_id: str, provider: str) -> str:
    return model_id.removeprefix(provider + "/")


def _auth_headers(provider: str, key: str) -> Dict[str, str]:
    if provider == "gemini":
        return {"x-goog-api-key": key, "content-type": "application/json"}
    if provider == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01",
                "content-type": "application/json"}
    return {"content-type": "application/json", **({"authorization": f"Bearer {key}"} if key else {})}


# Self-description is deliberately not capability evidence. Ask the model
# for its own report, then independently verify supported response types.
CAPABILITY_PROMPT = (
    "Return only a JSON object with a capabilities array. List ONLY features "
    "you believe this exact deployed API model supports, not external tools: "
    + ", ".join(ALL_CAPABILITIES)
    + ". If uncertain, omit it. Example: {\"capabilities\":[\"chat\"]}."
)

def reported_capabilities(text: str) -> List[str]:
    try:
        cleaned = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", text.strip())
        data = json.loads(cleaned)
        values = data.get("capabilities") if isinstance(data, dict) else None
        return sorted({v for v in values if isinstance(v, str) and v in ALL_CAPABILITIES}) if isinstance(values, list) else []
    except (ValueError, TypeError):
        return []

def vision_challenge() -> tuple[str, str]:
    """A synthetic 32x32 PNG, with a random answer not present in the prompt."""
    colors = {"RED": (255, 0, 0), "GREEN": (0, 255, 0), "BLUE": (0, 0, 255),
              "YELLOW": (255, 255, 0)}
    answer = secrets.choice(tuple(colors))
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))
    raw = (b"\x00" + bytes(colors[answer]) * 32) * 32
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode(), answer

def _message(data):
    if not isinstance(data, dict) or data.get("error"):
        return {}
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        return msg if isinstance(msg, dict) else {}
    blocks = data.get("content")
    if isinstance(blocks, list):
        return {"content": " ".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"),
                "tool_calls": [{"function": {"name": b.get("name"), "arguments": b.get("input")}} for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]}
    return {}

def _valid_embedding(data):
    try:
        values = data["data"][0]["embedding"]
        return isinstance(values, list) and bool(values) and all(type(v) in (float, int) and math.isfinite(v) for v in values)
    except (KeyError, IndexError, TypeError, ValueError):
        return False

class ProbeResult:
    def __init__(self) -> None:
        self.capabilities: Set[str] = set()
        self.reported: List[str] = []
        self.availability: str = AVAIL_UNKNOWN
        self.detail: str = ""
        self.attempted = False

class ModelProber:
    """Bounded, typed checks; a 200 with no valid output is not success."""
    def __init__(self, concurrency: int = 2, timeout: float = 35.0, store=None, mode: str = MODE_FREE) -> None:
        self._sem = asyncio.Semaphore(concurrency)
        self._timeout = timeout
        self._store = store
        self._mode = mode
        self._free_ids: Set[str] = set()
        self._blocked: Dict[str, str] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._hints: Dict[str, Set[str]] = {}

    async def _request(self, client, provider, cfg, model, path, body):
        if provider in self._blocked:
            return None, self._blocked[provider], "provider cooldown"
        # Probe budget is distinct from the user/provider account allowance.
        if self._store is not None and not self._store.reserve_probe(
                provider, probe_daily_limit(provider, self._mode), total_limit=probe_total_daily_limit(self._mode)):
            return None, AVAIL_UNKNOWN, "daily probe budget exhausted"
        if provider == "openrouter":
            body["provider"] = {"allow_fallbacks": False}
            if model.endswith(":free") or self._mode == MODE_FREE:
                body["provider"]["max_price"] = {"prompt": 0, "completion": 0}
        # Native APIs are tested directly. Never use a fallback provider to
        # establish the health of the requested credential/model.
        style = cfg["style"]
        if style == "gemini":
            path = f"/models/{model}:generateContent"
            body = {"contents": [{"role": "user", "parts": [{"text": body["messages"][0]["content"]}]}],
                    "generationConfig": {"maxOutputTokens": body["max_tokens"]}}
        elif style == "ollama":
            path = "/api/chat"
            body = {"model": model, "messages": body["messages"], "stream": False,
                    "options": {"num_predict": body["max_tokens"]}}
        elif provider == "openai" and path == "/chat/completions":
            path = "/responses"
            body = {"model": model, "input": body["messages"],
                    "max_output_tokens": body["max_tokens"], "store": False}
        try:
            r = await client.post(cfg["base"].rstrip("/") + path, json=body,
                                  headers=_auth_headers(provider, cfg.get("key", os.getenv(cfg["env"], ""))),
                                  timeout=self._timeout)
            state, detail = classify_http_status(r.status_code, r.text)
            if state == AVAIL_OK:
                data = r.json()
                if not isinstance(data, dict):
                    return None, AVAIL_ERROR, "invalid response"
                if data.get("error"):
                    err = data["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    if not isinstance(code, int):
                        code = 502
                    state, detail = classify_http_status(code, str(err))
                    if code in (401, 402, 429) or state in (AVAIL_QUOTA, AVAIL_UNAUTHORISED):
                        self._blocked[provider] = state
                        if self._store is not None:
                            self._store.defer_provider(provider, HEALTH_TTL_SECONDS.get(state, 300))
                    return None, state, detail
                if style == "gemini":
                    parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts", [])
                    data = {"choices": [{"message": {"content": "".join(
                        str(p.get("text", "")) for p in parts if not p.get("thought"))}}]}
                elif style == "ollama":
                    data = {"choices": [{"message": data.get("message", {})}]}
                elif provider == "openai" and path == "/responses":
                    data = {"choices": [{"message": {"content": "".join(
                        str(p.get("text", "")) for item in data.get("output", [])
                        if item.get("type") == "message" for p in item.get("content", [])
                        if p.get("type") in ("text", "output_text"))}}]}
                return data, AVAIL_OK, ""
            if r.status_code in (401, 402, 429) or state in (AVAIL_QUOTA, AVAIL_UNAUTHORISED):
                self._blocked[provider] = state
                if self._store is not None:
                    delay = HEALTH_TTL_SECONDS.get(state, 300)
                    try:
                        delay = max(delay, int(r.headers.get("Retry-After", "0")))
                    except (ValueError, TypeError):
                        pass
                    self._store.defer_provider(provider, delay)
            return None, state, detail
        except (httpx.TimeoutException, httpx.RequestError, ValueError, TypeError, AttributeError) as exc:
            return None, AVAIL_ERROR, type(exc).__name__

    async def probe(self, model_id: str, provider: str) -> ProbeResult:
        result = ProbeResult()
        cfg = probe_config(provider, model_id)
        if not cfg:
            result.detail = "no configured probe endpoint"
            return result
        model = _strip_provider(model_id, provider)
        hints = self._hints.get(model_id, {CHAT})
        anthropic = cfg["style"] == "anthropic"
        native_text_only = cfg["style"] in ("gemini", "ollama") or provider == "openai"
        path = "/messages" if anthropic else "/chat/completions"
        def chat_body(content):
            return {"model": model, "max_tokens": 128 if self._mode == MODE_AVAILABLE else 384,
                    "messages": [{"role": "user", "content": content}]}

        async with self._sem, self._locks.setdefault(provider, asyncio.Lock()):
            if provider in self._blocked or (self._store is not None and
                    self._store.provider_in_cooldown(provider)):
                result.detail = "provider cooldown"
                return result
            async with httpx.AsyncClient() as client:
                if OCR in hints and CHAT not in hints and provider == "mistral":
                    uri, _expected = vision_challenge()
                    data, state, detail = await self._request(
                        client, provider, cfg, model, "/ocr",
                        {"model": model, "document": {"type": "image_url", "image_url": uri}})
                    result.attempted = state != AVAIL_UNKNOWN
                    result.availability, result.detail = state, detail
                    pages = data.get("pages") if isinstance(data, dict) else None
                    if state == AVAIL_OK and isinstance(pages, list) and pages:
                        result.capabilities.add(OCR)
                    elif state == AVAIL_OK:
                        result.availability, result.detail = AVAIL_ERROR, "invalid OCR output"
                    return result
                if EMBEDDING in hints and CHAT not in hints and not anthropic and not native_text_only:
                    data, state, detail = await self._request(client, provider, cfg, model, "/embeddings", {"model": model, "input": "probe"})
                    result.attempted = state != AVAIL_UNKNOWN
                    result.availability, result.detail = state, detail
                    if state == AVAIL_OK and _valid_embedding(data):
                        result.capabilities.add(EMBEDDING)
                    elif state == AVAIL_OK:
                        result.availability, result.detail = AVAIL_ERROR, "invalid embedding output"
                    return result

                if not hints & {CHAT, VISION, CODE, REASONING, TOOLS, "function_calling"}:
                    result.detail = "dedicated modality endpoint not implemented"
                    return result
                data, state, detail = await self._request(client, provider, cfg, model, path, chat_body(CAPABILITY_PROMPT))
                result.attempted = state != AVAIL_UNKNOWN
                result.availability, result.detail = state, detail
                msg = _message(data)
                text = msg.get("content") if isinstance(msg, dict) else None
                if state != AVAIL_OK:
                    return result
                if not isinstance(text, str) or not text.strip():
                    result.availability, result.detail = AVAIL_ERROR, "empty text output"
                    return result
                result.capabilities.add(CHAT)
                result.reported = reported_capabilities(text)

                # Only test capabilities supported by provider metadata or
                # reported by the model. Never assume a generated image/audio
                # is supported because a text model says it is.
                candidates = hints | set(result.reported)
                if native_text_only or self._mode == MODE_AVAILABLE:
                    # The curated list needs one valid HTTP-200 inference per
                    # model. Extra vision/tool probes would multiply quota use.
                    return result
                if VISION in candidates:
                    uri, expected = vision_challenge()
                    blocks = ([{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": uri.split(",", 1)[1]}}]
                              if anthropic else [{"type": "image_url", "image_url": {"url": uri}}])
                    blocks.append({"type": "text", "text": "What color is the square? Reply only RED, GREEN, BLUE or YELLOW."})
                    data, state, _ = await self._request(client, provider, cfg, model, path, chat_body(blocks))
                    answer = str(_message(data).get("content") or "").strip().upper().strip(".")
                    if state == AVAIL_OK and answer == expected:
                        result.capabilities.add(VISION)
                if candidates & {TOOLS, "function_calling"} and provider not in self._blocked:
                    nonce = secrets.token_hex(4)
                    schema = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}
                    body = chat_body("Call ping with x=" + nonce + ". Do not answer in text.")
                    if anthropic:
                        body["tools"] = [{"name": "ping", "description": "test", "input_schema": schema}]
                    else:
                        body["tools"] = [{"type": "function", "function": {"name": "ping", "description": "test", "parameters": schema}}]
                    data, state, _ = await self._request(client, provider, cfg, model, path, body)
                    for call in _message(data).get("tool_calls") or []:
                        try:
                            fn = call["function"]
                            args = fn["arguments"]
                            if isinstance(args, str):
                                args = json.loads(args)
                            if state == AVAIL_OK and fn["name"] == "ping" and args.get("x") == nonce:
                                result.capabilities.add(TOOLS)
                        except (KeyError, TypeError, AttributeError, ValueError):
                            pass
        return result


    async def probe_role(self, model_id: str, provider: str, role: str) -> Dict[str, Any]:
        """One canonical role prompt check with a deterministic validator.

        Counts against the same probe budget as availability probes
        (reserve_probe in _request). Returns a result dict for
        model_profiles.record_role_result; never raises for provider errors.
        """
        from .model_profiles import ROLE_PROMPTS, VALIDATORS, failure_class_for
        prompt, max_tokens = ROLE_PROMPTS[role]
        cfg = probe_config(provider, model_id)
        if not cfg:
            return {"score": None, "validator": "fail", "http_status": None,
                    "latency_ms": None, "failure_class": "provider_error"}
        model = _strip_provider(model_id, provider)
        anthropic = cfg["style"] == "anthropic"
        path = "/messages" if anthropic else "/chat/completions"
        body = {"model": model, "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
        async with self._sem, self._locks.setdefault(provider, asyncio.Lock()):
            if provider in self._blocked or (self._store is not None and
                    self._store.provider_in_cooldown(provider)):
                return {"score": None, "validator": "fail", "http_status": None,
                        "latency_ms": None, "failure_class": "rate_limited"}
            started = time.time()
            async with httpx.AsyncClient() as client:
                data, state, detail = await self._request(
                    client, provider, cfg, model, path, body)
            latency_ms = int((time.time() - started) * 1000)
        if state != AVAIL_OK:
            return {"score": None, "validator": "fail",
                    "http_status": None, "latency_ms": latency_ms,
                    "failure_class": failure_class_for(state, detail)}
        text = _message(data).get("content")
        verdict = VALIDATORS[role](text)
        result = {"score": verdict["score"], "validator": verdict["validator"],
                  "http_status": 200, "latency_ms": latency_ms,
                  "failure_class": None if verdict["validator"] == "pass"
                  else "schema_invalid"}
        if "schema_valid" in verdict:
            result["schema_valid"] = verdict["schema_valid"]
        return result

    @property
    def blocked_providers(self) -> Dict[str, str]:
        return dict(self._blocked)


# ── Orchestration ────────────────────────────────────────────────────────────
async def fetch_declared_maps() -> Dict[str, Dict[str, List[str]]]:
    """Pull provider catalogues that publish capabilities directly.

    Returns {provider: {bare_model_id: [capabilities]}}. Failures are
    non-fatal - a provider we cannot reach simply contributes nothing and
    its models fall through to probing or heuristics.
    """
    out: Dict[str, Dict[str, List[str]]] = {}

    async with httpx.AsyncClient(timeout=30.0) as client:
        # OpenRouter: richest source, covers the bulk of the catalogue.
        key = os.getenv("OPENROUTER_API_KEY", "")
        if key:
            try:
                r = await client.get(
                    "https://openrouter.ai/api/v1/models?output_modalities=all",
                    headers={"Authorization": f"Bearer {key}"},
                )
                if r.status_code == 200:
                    table: Dict[str, List[str]] = {}
                    for entry in r.json().get("data", []):
                        mid = entry.get("id")
                        if mid:
                            table[mid] = capabilities_from_openrouter(entry)
                    out["openrouter"] = table
                    logger.info("Declared capabilities for %d OpenRouter models", len(table))
            except Exception as exc:
                logger.warning("OpenRouter capability fetch failed: %s", exc)

        # Gemini: supportedGenerationMethods per model.
        gkey = os.getenv("GOOGLE_AI_STUDIO_KEY") or os.getenv("GEMINI_API_KEY") or ""
        if gkey:
            try:
                r = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": gkey},
                )
                if r.status_code == 200:
                    table = {}
                    for entry in r.json().get("models", []):
                        name = entry.get("name", "")
                        if name.startswith("models/"):
                            name = name[7:]
                        if name:
                            table[name] = capabilities_from_gemini(
                                entry.get("supportedGenerationMethods", []))
                    out["gemini"] = table
                    logger.info("Declared capabilities for %d Gemini models", len(table))
            except Exception as exc:
                logger.warning("Gemini capability fetch failed: %s", exc)

    return out


async def refresh_capabilities(
    models: Iterable[Any],
    store: "CapabilityStore",
    *,
    mode: Optional[str] = None,
    probe_limit: int = 0,
    force: bool = False,
    refresh_metadata: bool = True,
) -> Dict[str, Any]:
    """Bring the store up to date for the given models.

    ``models`` are objects with ``.id``, ``.provider`` and ``.capabilities``
    (i.e. registry ModelInfo). Declared metadata is applied to everything;
    probing is limited to what the mode allows and to models not yet probed.
    ``probe_limit`` of 0 means no limit.
    """
    mode = mode or probe_mode()
    declared = await fetch_declared_maps() if refresh_metadata else {}
    now = time.time()

    stats = {"declared": 0, "probed": 0, "heuristic": 0, "skipped_probe": 0,
             "mode": mode, "errors": 0}

    to_probe: List[tuple] = []
    hints: Dict[str, Set[str]] = {}
    # Exact, operator-confirmed, budgeted cloud probes only. Never infer
    # zero-cost execution from a provider name or a public catalog label.

    for m in models:
        mid = getattr(m, "id", None)
        if not mid:
            continue
        provider = getattr(m, "provider", "") or ""
        existing = store.get(mid)
        record = existing or CapabilityRecord(model_id=mid, provider=provider)
        record.provider = provider or record.provider
        record.checked_at = now

        # Stage 1: declared
        bare = _strip_provider(mid, provider)
        table = declared.get(provider) or {}
        caps = table.get(bare) or table.get(mid)
        if caps:
            record.capabilities = compatible_capabilities(caps)
            record.source = "declared"
            stats["declared"] += 1
        elif not existing or existing.source == "heuristic" or not existing.capabilities:
            # Fall back to whatever the registry guessed from the name.
            record.capabilities = sorted(set(getattr(m, "capabilities", []) or []))
            record.source = "heuristic"
            stats["heuristic"] += 1

        # These models are checked directly against their pinned worker's
        # /api/tags by ModelRegistry. Probing the hub's localhost would return
        # a misleading 404 for models hosted on backup or zombie-pc.
        from .ollama_node_router import LOCAL_OLLAMA_PLACEMENT
        if (provider == "ollama" and
                mid.removeprefix("ollama/") in LOCAL_OLLAMA_PLACEMENT):
            record.capabilities = sorted(set(getattr(m, "capabilities", []) or []))
            record.source = "declared"
            record.availability = AVAIL_OK
            record.availability_detail = "Verified on pinned Ollama worker /api/tags"
            stats["declared"] += 1
            store.put(record)
            if mode != MODE_AVAILABLE or not provider_is_probeable(provider, mode):
                continue

        store.put(record)

        # Stage 2: probe candidates. Pinned local Ollama was handled above.
        # All other Ollama IDs can route to hosted/cloud models; "free" mode
        # must not automatically generate on those IDs. Catalog GETs remain.
        if mode == MODE_FREE and provider == "ollama":
            stats["skipped_probe"] += 1
            continue
        supported_probe = bool(set(record.capabilities) & {CHAT, VISION, CODE, REASONING, TOOLS, "function_calling", EMBEDDING, OCR})
        if mode == MODE_AVAILABLE and provider == "openrouter" and not mid.endswith(":free"):
            # No paid OpenRouter overage: only zero-priced variants are probed
            # or served through the curated list.
            stats["skipped_probe"] += 1
            continue
        if supported_probe and provider in PROBE_ENDPOINTS and (
            provider_is_probeable(provider, mode) or
            (mode in (MODE_FREE, MODE_AVAILABLE) and confirmed_free_probe(m))
        ):
            if not store.provider_in_cooldown(provider) and (force or store.needs_probe(mid)):
                to_probe.append((mid, provider))
                hints[mid] = set(record.capabilities)
                if record.reported_at and 0 <= now - record.reported_at < 24 * 3600:
                    hints[mid].update(record.reported_capabilities)
            else:
                stats["skipped_probe"] += 1

    # Oldest evidence first, including never-checked models. A stable sort
    # prevents repeatedly testing the first models in the catalog.
    free_ids = {m.id for m in models if confirmed_free_probe(m)}
    def _priority(mid: str) -> int:
        name = mid.lower()
        score = 50
        if mid == "mistral/mistral-ocr-latest":
            score -= 80
        for token, delta in ((":free", -40), ("ocr", -50), ("flash", -18), ("mini", -16),
                             ("small", -14), ("lite", -14), ("latest", -10),
                             ("medium", -6), ("large", 8), ("ultra", 14),
                             ("pro", 6), ("opus", 16), ("preview", 10),
                             ("experimental", 12), ("embedding", 20)):
            if token in name:
                score += delta
        return score
    to_probe.sort(key=lambda item: (
        0 if item[0] in free_ids else 1,
        _priority(item[0]),
        0 if store.get(item[0]).availability == AVAIL_OK or store.get(item[0]).runtime_availability == AVAIL_OK else 1,
        max(store.get(item[0]).probed_at, store.get(item[0]).runtime_at),
        item[1], item[0],
    ))
    if probe_limit and len(to_probe) > probe_limit:
        # Round-robin across providers instead of letting the largest catalog
        # monopolize all scheduled slots.
        from collections import deque
        queues = {}
        for item in to_probe:
            if not store.provider_in_cooldown(item[1]):
                queues.setdefault(item[1], deque()).append(item)
        to_probe = []
        while queues and len(to_probe) < probe_limit:
            for provider in list(queues):
                to_probe.append(queues[provider].popleft())
                if not queues[provider]:
                    del queues[provider]
                if len(to_probe) >= probe_limit:
                    break

    if to_probe:
        probe_started = time.time()
        prober = ModelProber(store=store, mode=mode)
        prober._hints = hints
        logger.info("Probing %d models (mode=%s)", len(to_probe), mode)
        results = await asyncio.gather(
            *(prober.probe(mid, prov) for mid, prov in to_probe),
            return_exceptions=True,
        )
        for (mid, prov), res in zip(to_probe, results):
            rec = store.get(mid) or CapabilityRecord(model_id=mid, provider=prov)
            if rec.runtime_at > probe_started:
                continue
            if isinstance(res, Exception):
                rec.availability = AVAIL_ERROR
                rec.availability_detail = type(res).__name__
                stats["errors"] += 1
            else:
                if not res.attempted:
                    stats["skipped_probe"] += 1
                    continue
                rec.availability = res.availability
                rec.availability_detail = res.detail
                stats["probed"] += 1
                if res.capabilities:
                    rec.capabilities = compatible_capabilities(set(rec.capabilities) | res.capabilities)
                    rec.verified_at.update({cap: time.time() for cap in res.capabilities})
                    rec.reported_capabilities = res.reported
                    rec.reported_at = time.time()
                    rec.source = "probed"
                # Failure says nothing about supported capabilities. Keep
                # discovery metadata so a later successful retry can recover.
            rec.probed_at = time.time()
            store.put(rec)

    # Role profiles: rotating, rarer than availability probes, only for
    # models already curated (HTTP-200 chat verified). Same probe budget:
    # every role check reserves through reserve_probe like any probe.
    # CAPABILITY_ROLE_PROBE_LIMIT caps role checks per cycle (default 8);
    # 0 disables. Oldest role evidence first.
    try:
        role_limit = max(0, min(96, int(os.getenv("CAPABILITY_ROLE_PROBE_LIMIT", "8"))))
    except ValueError:
        role_limit = 8
    if role_limit and mode == MODE_AVAILABLE:
        from .model_profiles import CHECKED_ROLES, normalize_profile, record_role_result
        curated = []
        for m in models:
            mid = getattr(m, "id", None)
            provider = getattr(m, "provider", "") or ""
            rec = store.get(mid) if mid else None
            if not mid or rec is None or provider not in PROBE_ENDPOINTS:
                continue
            if provider == "openrouter" and not mid.endswith(":free"):
                continue
            if rec.effective_availability() != AVAIL_OK:
                continue
            if CHAT not in rec.verified_capabilities():
                continue
            if store.provider_in_cooldown(provider):
                continue
            profile = normalize_profile(rec.profile, capabilities=rec.capabilities)
            for role in CHECKED_ROLES:
                entry = profile["roles"][role]
                if entry["status"] in ("not_checked", "stale"):
                    curated.append((entry.get("last_verified_at") or "", mid, provider, role))
                    break
        curated.sort()
        done = 0
        for _stamp, mid, provider, role in curated:
            if done >= role_limit:
                break
            prober = ModelProber(store=store, mode=mode)
            outcome = await prober.probe_role(mid, provider, role)
            rec = store.get(mid)
            if rec is None:
                continue
            if outcome.get("failure_class") == "rate_limited" and outcome.get("score") is None \
                    and store.provider_in_cooldown(provider):
                stats["skipped_probe"] += 1
                continue
            rec.profile = record_role_result(rec.profile, role, **outcome)
            store.put(rec)
            done += 1
        stats["role_probed"] = done

    store.save()
    stats["store_total"] = len(store.all())
    return stats


# Module-level singleton so the registry and MCP tools share one store.
_store: Optional[CapabilityStore] = None


def get_store() -> CapabilityStore:
    global _store
    if _store is None:
        _store = CapabilityStore()
    return _store
