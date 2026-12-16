"""Shared Google Gemini / AI Studio integration using the supported google-genai SDK.

`GEMINI_API_KEY` is the canonical Gemini Developer API credential. Historical
TriForce aliases remain accepted only for compatibility with existing installs.
No credential value is ever logged.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from ..config import get_settings

logger = logging.getLogger("ailinux.google_genai")

CANONICAL_KEY_ENV = "GOOGLE_AI_STUDIO_KEY"
LEGACY_KEY_ENVS = ("GEMINI_API_KEY", "GOOGLE_GEMINI_KEY")


def resolve_api_key() -> str | None:
    """Resolve one Gemini Developer API key without exposing it.

    New installs should use GEMINI_API_KEY. Legacy aliases are retained so an
    upgrade never silently loses a working AI Studio credential.
    """
    canonical = os.getenv(CANONICAL_KEY_ENV)
    if canonical:
        return canonical

    settings = get_settings()
    for attr in ("google_ai_studio_key", "gemini_api_key"):
        configured = getattr(settings, attr, None)
        if configured:
            return str(configured)

    return next((value for name in LEGACY_KEY_ENVS if (value := os.getenv(name))), None)


def configured_key_names() -> tuple[str, ...]:
    return tuple(name for name in (CANONICAL_KEY_ENV, *LEGACY_KEY_ENVS) if os.getenv(name))


def warn_on_ambiguous_environment() -> None:
    if len(configured_key_names()) > 1:
        logger.info("Separate Gemini credentials configured")


# Only source labels, never secrets. First successful catalogue wins per ID.
_sources: dict[str, str] = {}


def model_key(model: str) -> str | None:
    source = _sources.get(model.removeprefix("gemini/"))
    if source == "direct":
        return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_GEMINI_KEY") or get_settings().gemini_api_key
    if source == "studio":
        return resolve_ai_studio_key()
    return resolve_api_key()


async def discover_google(client, settings):
    import httpx
    rows, sources, seen = {}, {}, set()
    for source, key in (("studio", getattr(settings, "google_ai_studio_key", None)),
                        ("direct", settings.gemini_api_key)):
        if not key or key in seen:
            continue
        seen.add(key)
        token = None
        tokens = set()
        try:
            while token not in tokens and len(tokens) < 50:
                tokens.add(token)
                params = {"pageSize": 1000}
                if token:
                    params["pageToken"] = token
                response = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": key}, params=params)
                response.raise_for_status()
                page = response.json()
                for row in page.get("models", []):
                    name = row["name"].removeprefix("models/")
                    if name and name not in rows:
                        rows[name] = row
                        sources[name] = source
                token = page.get("nextPageToken")
                if not token:
                    break
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("Google discovery source=%s status=%s", source,
                           getattr(getattr(exc, "response", None), "status_code", type(exc).__name__))
    _sources.update(sources)
    return list(rows.values())


def resolve_ai_studio_key() -> str | None:
    """Resolve the explicitly separate Google AI Studio credential."""
    value = os.getenv("GOOGLE_AI_STUDIO_KEY")
    if value:
        return value
    settings = get_settings()
    configured = getattr(settings, "google_ai_studio_key", None)
    return str(configured) if configured else None

def create_client(api_key: str | None = None):
    """Create a Gemini Developer API client using the supported Google Gen AI SDK."""
    try:
        from google import genai
    except ImportError as exc:  # pragma: no cover - installation contract
        raise RuntimeError("google-genai is not installed") from exc

    key = api_key or resolve_api_key()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    warn_on_ambiguous_environment()
    return genai.Client(api_key=key)


def text_contents(messages: list[dict[str, Any]]):
    """Convert OpenAI-style text messages to google.genai Content objects.

    Returns `(system_instruction, contents)` so system prompts use the native
    `system_instruction` channel instead of being disguised as user messages.
    """
    from google.genai import types

    system_chunks: list[str] = []
    contents: list[types.Content] = []
    for message in messages:
        role = str(message.get("role") or "user")
        text = message.get("content") or ""
        if not isinstance(text, str) or not text:
            continue
        if role == "system":
            system_chunks.append(text)
            continue
        contents.append(
            types.Content(
                role="model" if role == "assistant" else "user",
                parts=[types.Part.from_text(text=text)],
            )
        )
    return "\n\n".join(system_chunks) or None, contents
