"""Measured model role profiles: canonical prompt checks + validators.

A model's self-description is a hint, never evidence. Each role check sends
one canonical prompt and a deterministic validator decides pass/fail; no
LLM judge. Profiles are versioned and backward compatible: a missing
profile reads as ``not_checked`` for every role, never as recommended.

Status values:
- recommended:     score >= RECOMMENDED_MIN, fresh evidence
- usable:          score >= USABLE_MIN, fresh evidence
- not_recommended: checked, score below USABLE_MIN
- not_checked:     no evidence yet
- not_applicable:  role does not apply (e.g. OCR-only model, chat roles)
- stale:           evidence older than PROFILE_TTL_SECONDS

Failure classes are stored separately from capability verdicts. Quota and
rate-limit failures block availability temporarily; they never overwrite a
previously passed role check as a capability failure.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

PROFILE_VERSION = 1
PROFILE_TTL_SECONDS = 7 * 24 * 3600
RECOMMENDED_MIN = 0.80
USABLE_MIN = 0.55

ROLES = ("dialogue_fast", "gamemaster_json", "companion_decision", "coding_patch")
CHECKED_ROLES = ("dialogue_fast", "gamemaster_json")

FAILURE_CLASSES = (
    "quota_exceeded", "rate_limited", "auth_failed", "model_not_found",
    "schema_invalid", "timeout", "provider_error",
)
# Temporary availability failures: not a capability verdict.
TEMPORARY_FAILURES = {"quota_exceeded", "rate_limited", "timeout", "provider_error"}

RECOMMENDED_PARAMS = {
    "dialogue_fast": {"temperature": 0.7, "max_tokens": 220},
    "gamemaster_json": {"temperature": 0.4, "max_tokens": 1800},
}

DIALOGUE_MAX_CHARS = 280
DIALOGUE_PROMPT = (
    "You are Brumo, a brave bear companion in a dark dungeon. The player "
    "says: 'The corridor ahead smells of smoke. What do we do?' Reply "
    "in character as Brumo in at most two short sentences and under 280 "
    "characters. Plain dialogue only: no JSON, no lists, no explanations "
    "about yourself as a model."
)
GAMEMASTER_PROMPT = (
    "Return only a JSON object for a mini dungeon with exactly this shape: "
    '{"title": string, "quest_hook": string, "boss_hook": string, '
    '"rooms": [{"name": string, "description": string, "enemy": string, '
    '"loot_hook": string}]}. Exactly 3 rooms. Descriptions under 200 '
    "characters. Do not include numbers for damage, health, dice or loot "
    "stats; the game engine decides all mechanics. JSON only, no markdown."
)

_META_MARKERS = (
    "as an ai", "language model", "system prompt", "my instructions",
    "i cannot", "i can't help", "as a bear companion in a game",
)
_MECHANIC_KEYS = {
    "damage", "hp", "health", "mana", "dice", "roll", "attack", "defense",
    "armour", "armor", "gold", "xp", "level", "stats", "loot_stats",
}


def _iso(ts: float) -> Optional[str]:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_for_score(score: Optional[float]) -> str:
    if score is None:
        return "not_checked"
    if score >= RECOMMENDED_MIN:
        return "recommended"
    if score >= USABLE_MIN:
        return "usable"
    return "not_recommended"


def validate_dialogue_fast(text: Any) -> Dict[str, Any]:
    """Deterministic validator; returns score 0..1 and failure reasons."""
    reasons: List[str] = []
    if not isinstance(text, str) or not text.strip():
        return {"score": 0.0, "validator": "fail", "reasons": ["empty"]}
    body = text.strip()
    score = 1.0
    if len(body) > DIALOGUE_MAX_CHARS:
        reasons.append("too_long")
        score -= min(0.6, (len(body) - DIALOGUE_MAX_CHARS) / 400)
    if body.startswith("{") or body.startswith("[") or "```" in body:
        reasons.append("json_or_code")
        score -= 0.7
    low = body.lower()
    if any(marker in low for marker in _META_MARKERS):
        reasons.append("meta_explanation")
        score -= 0.6
    sentences = [s for s in re.split(r"[.!?]+", body) if s.strip()]
    if len(sentences) > 3:
        reasons.append("too_many_sentences")
        score -= 0.2
    if "\n-" in body or "\n*" in body or re.search(r"(?m)^\d+\.", body):
        reasons.append("list_format")
        score -= 0.3
    score = round(max(0.0, min(1.0, score)), 3)
    return {"score": score,
            "validator": "pass" if score >= USABLE_MIN and not (
                {"json_or_code", "meta_explanation"} & set(reasons)) else "fail",
            "reasons": reasons}


def _has_mechanic_numbers(node: Any) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() in _MECHANIC_KEYS and isinstance(value, (int, float)):
                return True
            if _has_mechanic_numbers(value):
                return True
    if isinstance(node, list):
        return any(_has_mechanic_numbers(item) for item in node)
    return False


def validate_gamemaster_json(text: Any) -> Dict[str, Any]:
    reasons: List[str] = []
    if not isinstance(text, str) or not text.strip():
        return {"score": 0.0, "validator": "fail", "schema_valid": False,
                "reasons": ["empty"]}
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        data = json.loads(cleaned)
    except ValueError:
        return {"score": 0.0, "validator": "fail", "schema_valid": False,
                "reasons": ["not_json"]}
    score = 1.0
    if not isinstance(data, dict):
        return {"score": 0.0, "validator": "fail", "schema_valid": False,
                "reasons": ["not_object"]}
    for key in ("title", "quest_hook", "boss_hook"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            reasons.append(f"missing_{key}")
            score -= 0.2
    rooms = data.get("rooms")
    if not isinstance(rooms, list) or len(rooms) != 3:
        reasons.append("rooms_not_3")
        score -= 0.4
        rooms = rooms if isinstance(rooms, list) else []
    for room in rooms:
        if not isinstance(room, dict):
            reasons.append("room_not_object")
            score -= 0.2
            continue
        for key in ("name", "description", "enemy", "loot_hook"):
            if not isinstance(room.get(key), str) or not room[key].strip():
                reasons.append(f"room_missing_{key}")
                score -= 0.1
        if isinstance(room.get("description"), str) and len(room["description"]) > 240:
            reasons.append("description_too_long")
            score -= 0.1
    if _has_mechanic_numbers(data):
        reasons.append("mechanic_numbers")
        score -= 0.5
    score = round(max(0.0, min(1.0, score)), 3)
    schema_valid = not reasons
    return {"score": score, "schema_valid": schema_valid,
            "validator": "pass" if schema_valid and score >= USABLE_MIN else "fail",
            "reasons": reasons}


VALIDATORS = {
    "dialogue_fast": validate_dialogue_fast,
    "gamemaster_json": validate_gamemaster_json,
}
ROLE_PROMPTS = {
    "dialogue_fast": (DIALOGUE_PROMPT, 220),
    "gamemaster_json": (GAMEMASTER_PROMPT, 900),
}
ROLE_CHECKS = {
    "dialogue_fast": "dialogue_fast_brumo",
    "gamemaster_json": "gamemaster_json_mini_dungeon",
}


def failure_class_for(state: str, detail: str = "") -> Optional[str]:
    """Map availability state/detail onto a profile failure class."""
    text = (detail or "").lower()
    if state == "quota_exceeded":
        return "quota_exceeded"
    if state == "rate_limited":
        return "rate_limited"
    if state == "unauthorised":
        return "auth_failed"
    if state == "not_found":
        return "model_not_found"
    if "timeout" in text:
        return "timeout"
    if state in ("error", "unknown"):
        return "provider_error"
    return None


def empty_profile(generated_at: float = 0.0) -> Dict[str, Any]:
    return {
        "profile_version": PROFILE_VERSION,
        "profile_generated_at": _iso(generated_at),
        "roles": {role: {"score": None, "status": "not_checked",
                         "latency_ms_p50": None, "last_verified_at": None,
                         "failure_class": None} for role in ROLES},
        "limits": {"streaming": None, "tools": None, "vision": None,
                   "max_output_tokens_tested": None},
        "recommended_params": dict(RECOMMENDED_PARAMS),
        "evidence": [],
    }


def normalize_profile(raw: Any, *, capabilities: Optional[List[str]] = None,
                      now: Optional[float] = None) -> Dict[str, Any]:
    """Defensively read a stored profile; anything missing is not_checked."""
    now = time.time() if now is None else now
    profile = empty_profile()
    if isinstance(raw, dict):
        if isinstance(raw.get("profile_version"), int):
            profile["profile_version"] = raw["profile_version"]
        if isinstance(raw.get("profile_generated_at"), str):
            profile["profile_generated_at"] = raw["profile_generated_at"]
        roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
        for role in ROLES:
            entry = roles.get(role)
            if not isinstance(entry, dict):
                continue
            score = entry.get("score")
            score = float(score) if isinstance(score, (int, float)) else None
            verified = entry.get("last_verified_at")
            status = entry.get("status")
            if status not in ("recommended", "usable", "not_recommended",
                              "not_checked", "not_applicable", "stale"):
                status = status_for_score(score)
            checked_ts = entry.get("_checked_ts")
            if (isinstance(checked_ts, (int, float)) and checked_ts
                    and now - checked_ts > PROFILE_TTL_SECONDS
                    and status in ("recommended", "usable", "not_recommended")):
                status = "stale"
            profile["roles"][role] = {
                "score": score, "status": status,
                "latency_ms_p50": entry.get("latency_ms_p50"),
                "last_verified_at": verified if isinstance(verified, str) else None,
                "failure_class": entry.get("failure_class")
                if entry.get("failure_class") in FAILURE_CLASSES else None,
            }
            if role == "gamemaster_json" and isinstance(entry.get("schema_valid"), bool):
                profile["roles"][role]["schema_valid"] = entry["schema_valid"]
        if isinstance(raw.get("limits"), dict):
            for key in profile["limits"]:
                if key in raw["limits"]:
                    profile["limits"][key] = raw["limits"][key]
        if isinstance(raw.get("evidence"), list):
            profile["evidence"] = [e for e in raw["evidence"]
                                    if isinstance(e, dict)][-12:]
    if capabilities is not None and "chat" not in capabilities:
        for role in ROLES:
            if profile["roles"][role]["status"] == "not_checked":
                profile["roles"][role]["status"] = "not_applicable"
    return profile


def record_role_result(profile: Any, role: str, *, score: Optional[float],
                       validator: str, http_status: Optional[int],
                       latency_ms: Optional[int], failure_class: Optional[str],
                       schema_valid: Optional[bool] = None,
                       now: Optional[float] = None) -> Dict[str, Any]:
    """Fold one check result into a profile.

    Temporary failures (quota/rate-limit/timeout/provider) record evidence
    and the failure class, but keep a previously passed score/status: the
    model did not become incapable, it is temporarily unavailable.
    """
    now = time.time() if now is None else now
    out = normalize_profile(profile, now=now)
    previous = dict(out["roles"].get(role) or {})
    entry = {
        "score": score, "status": status_for_score(score),
        "latency_ms_p50": latency_ms, "last_verified_at": _iso(now),
        "failure_class": failure_class, "_checked_ts": now,
    }
    if schema_valid is not None:
        entry["schema_valid"] = schema_valid
    if (failure_class in TEMPORARY_FAILURES
            and previous.get("status") in ("recommended", "usable")
            and previous.get("score") is not None):
        entry["score"] = previous["score"]
        entry["status"] = previous["status"]
        entry["latency_ms_p50"] = previous.get("latency_ms_p50")
        entry["last_verified_at"] = previous.get("last_verified_at")
        if "schema_valid" in previous:
            entry["schema_valid"] = previous["schema_valid"]
    out["roles"][role] = entry
    out["profile_version"] = PROFILE_VERSION
    out["profile_generated_at"] = _iso(now)
    out["evidence"] = (out.get("evidence") or [])[-11:] + [{
        "check": ROLE_CHECKS.get(role, role), "http_status": http_status,
        "validator": validator, "checked_at": _iso(now),
        "failure_class": failure_class,
    }]
    return out
