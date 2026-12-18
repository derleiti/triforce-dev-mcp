"""Public MCP's positive allowlist and shared anonymous work admission."""
from __future__ import annotations

import asyncio
import os
from typing import Any
from urllib.parse import urlsplit

GUEST_TOOLS = frozenset({"chat", "models", "search", "crawl"})
GUEST_CALL_ALIASES = {"list_models": "models", "web_search": "search", "crawl_url": "crawl"}
GUEST_LIMITS = {"chat": 8, "search": 15, "crawl": 3}
GUEST_TOTAL_LIMIT = 20
WINDOW_SECONDS = 60
MAX_CHAT_TOKENS = 256
MAX_CHAT_CHARS = 4_000

# Shared across the Redis deployment, including all workers, clients, aliases,
# and transports. Same hash tag allows an atomic script on Redis Cluster.
_TOTAL_KEY = "triforce:{mcp_guest}:aggregate:v1"
_FAMILY_KEY = "triforce:{mcp_guest}:family:v1:"
_RESERVE_BUDGET = """
local total = tonumber(redis.call('GET', KEYS[1]) or '0')
local family = tonumber(redis.call('GET', KEYS[2]) or '0')
local retry = 0
if total >= tonumber(ARGV[1]) then
    retry = math.max(retry, redis.call('TTL', KEYS[1]), 1)
end
if family >= tonumber(ARGV[2]) then
    retry = math.max(retry, redis.call('TTL', KEYS[2]), 1)
end
if retry > 0 then return retry end
for i = 1, 2 do
    if redis.call('INCR', KEYS[i]) == 1 then
        redis.call('EXPIRE', KEYS[i], tonumber(ARGV[3]))
    end
end
return 0
"""


class GuestPolicyError(Exception):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def is_public_guest(request: Any) -> bool:
    return getattr(getattr(request, "state", None), "mcp_auth_method", None) == "public_guest"


def canonical_guest_tool(name: str) -> str:
    name = name.removeprefix("triforce_")
    return GUEST_CALL_ALIASES.get(name, name)


def guest_ollama_model() -> str | None:
    """Opt in to one locally pinned model on this host; never use cloud fallback."""
    model = os.getenv("MCP_GUEST_OLLAMA_MODEL", "").strip()
    if not model.startswith("ollama/"):
        return None
    from ..services.ollama_node_router import local_model_endpoint
    endpoint = local_model_endpoint(model)
    if endpoint is None or endpoint.node_id != "hetzner":
        return None
    if endpoint.base_url not in {"http://127.0.0.1:11434", "http://[::1]:11434"}:
        return None
    return model


async def reserve_guest_budget(redis: Any, family: str) -> None:
    try:
        retry = await asyncio.wait_for(
            redis.eval(_RESERVE_BUDGET, 2, _TOTAL_KEY, _FAMILY_KEY + family,
                       GUEST_TOTAL_LIMIT, GUEST_LIMITS[family], WINDOW_SECONDS),
            timeout=1.5,
        )
        if type(retry) is not int or not 0 <= retry <= WINDOW_SECONDS:
            raise ValueError("Invalid budget response")
    except Exception:
        # Never turn a Redis outage into an unmetered guest execution path.
        raise GuestPolicyError(
            "MCP_GUEST_BUDGET_UNAVAILABLE", "Guest service is temporarily unavailable."
        ) from None
    if retry:
        raise GuestPolicyError(
            "MCP_GUEST_RATE_LIMIT", "Shared guest limit reached. Try again later.",
            retry_after=retry,
        )


def prepare_guest_arguments(name: str, args: Any) -> dict[str, Any]:
    """Accept only the bounded subset; do not forward additional parameters."""
    def invalid(message: str) -> GuestPolicyError:
        return GuestPolicyError("MCP_GUEST_INVALID_ARGUMENTS", message)

    if not isinstance(args, dict):
        raise invalid("Tool arguments must be an object.")
    if name == "chat":
        model = guest_ollama_model()
        if not model:
            raise GuestPolicyError("MCP_GUEST_CHAT_UNAVAILABLE", "Guest chat is not configured.")
        if set(args) - {"message", "model", "max_tokens"} or args.get("model", model) != model:
            raise invalid("Guest chat accepts text with the configured guest model only.")
        message = args.get("message")
        tokens = args.get("max_tokens", MAX_CHAT_TOKENS)
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_CHAT_CHARS:
            raise invalid("Provide a non-empty text message of at most 4000 characters.")
        if type(tokens) is not int or not 1 <= tokens <= MAX_CHAT_TOKENS:
            raise invalid("Guest chat max_tokens must be between 1 and 256.")
        return {"model": model, "message": message, "max_tokens": tokens}
    if name == "search":
        if set(args) - {"query", "max_results", "lang", "mode", "synthesize"}:
            raise invalid("Guest search accepts only bounded web search options.")
        query = args.get("query")
        limit = args.get("max_results", 10)
        lang = args.get("lang", "de")
        if (not isinstance(query, str) or not query.strip() or len(query) > 400
            or type(limit) is not int or not 3 <= limit <= 10
            or lang not in ("de", "en")
            or args.get("mode", "web") not in ("web", "auto", "fast")
            or args.get("synthesize", False) is not False):
            raise invalid("Guest search allows short queries, 3–10 results, and no AI synthesis.")
        return {"query": query, "max_results": limit, "lang": lang, "mode": "web", "synthesize": False}
    if name == "crawl":
        pages = args.get("max_pages", 1)
        if set(args) - {"url", "max_pages"} or type(pages) is not int or pages != 1:
            raise invalid("Guest crawl is limited to one page per request.")
        url = args.get("url")
        if not isinstance(url, str) or len(url) > 2048 or any(ord(char) < 33 for char in url):
            raise invalid("Provide one public HTTP(S) URL.")
        try:
            target = urlsplit(url)
            if target.scheme not in ("http", "https") or not target.hostname or target.username is not None or target.password is not None:
                raise ValueError
        except ValueError:
            raise invalid("Provide one public HTTP(S) URL.") from None
        # The existing crawler's public network restrictions still apply.
        return {"url": url, "max_pages": 1}
    if name == "models" and not args:
        return {}
    raise invalid("This guest tool does not accept those arguments.")


def guest_tool_schema(tool: dict[str, Any]) -> dict[str, Any] | None:
    """Advertise the same argument contract that this surface enforces."""
    name = tool.get("name")
    properties: dict[str, Any] = {}
    required: list[str] = []
    if name == "chat":
        model = guest_ollama_model()
        if model is None:
            return None
        description = "Send text to the configured self-hosted guest model, subject to the shared rate limit."
        properties = {
            "message": {"type": "string", "maxLength": MAX_CHAT_CHARS},
            "model": {"type": "string", "enum": [model]},
            "max_tokens": {"type": "integer", "minimum": 1, "maximum": MAX_CHAT_TOKENS, "default": MAX_CHAT_TOKENS},
        }
        required = ["message"]
    elif name == "models":
        description = "List the configured guest chat model, if enabled."
    elif name == "search":
        description = "Search the public web, without AI synthesis, subject to the shared rate limit."
        properties = {
            "query": {"type": "string", "maxLength": 400},
            "max_results": {"type": "integer", "minimum": 3, "maximum": 10, "default": 10},
            "lang": {"type": "string", "enum": ["de", "en"], "default": "de"},
        }
        required = ["query"]
    elif name == "crawl":
        description = "Queue one public web page for crawling, subject to the shared rate limit. Guest access does not include global crawl job status."
        properties = {
            "url": {"type": "string", "maxLength": 2048},
            "max_pages": {"type": "integer", "enum": [1], "default": 1},
        }
        required = ["url"]
    else:
        return None
    return {**tool, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False,
    }}
