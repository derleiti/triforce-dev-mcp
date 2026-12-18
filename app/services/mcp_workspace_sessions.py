"""Session-scoped pairing between public MCP clients and local workspace nodes.

Two compatible pairing directions are supported:

1. Preferred web flow: opening the TriForce MCP page creates a fresh one-time
   pairing code. The local helper registers against that code and waits. The
   user posts the code in ChatGPT/Codex, which calls ``workspace_pair`` to bind
   the waiting helper to that MCP session.
2. Legacy/session-first flow: ``workspace_status`` may create a code already
   tied to an MCP session and the helper can connect directly with it.

Pairing codes are short-lived and single-use. Web-first ticket metadata is persisted by hash so a backend restart or multi-worker handoff does not invalidate an otherwise live Android/Helper pairing code; raw codes are never persisted.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
import uuid
from typing import Any, Optional

PAIR_TTL_SECONDS = 15 * 60
RECONNECT_TTL_SECONDS = 2 * 60 * 60
LEASE_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_WEB_PAIR_TICKETS = 2048
RESUME_TICKET_TTL_SECONDS = 60
SOCKET_TICKET_TTL_SECONDS = 60
HANDOFF_TICKET_TTL_SECONDS = 90
REDIS_LEASE_PREFIX = "triforce:workspace:lease:"
REDIS_RESUME_PREFIX = "triforce:workspace:resume:"
REDIS_ALIAS_PREFIX = "triforce:workspace:alias:"
REDIS_JOIN_PREFIX = "triforce:workspace:join:"
REDIS_PAIR_PREFIX = "triforce:workspace:pair-ticket:"
REDIS_PENDING_RESUME_PREFIX = "triforce:workspace:pending-resume:"

# Legacy/session-first pairing.
_SESSION_PAIR: dict[str, dict[str, Any]] = {}
_PAIR_INDEX: dict[str, str] = {}

# Preferred web-first pairing. Keyed by SHA-256(code); raw code is retained only
# in the ticket itself so it can be rendered on the one page that created it.
_WEB_PAIR: dict[str, dict[str, Any]] = {}

# Active MCP session -> live local workspace binding.
_SESSION_WORKSPACE: dict[str, dict[str, Any]] = {}
# Resume-token hash -> live/in-memory web pair key. Raw resume tokens are never persisted server-side.
_RESUME_INDEX: dict[str, str] = {}
# One-shot WebSocket reconnect tickets. Values contain the raw resume token only
# in process memory for at most 60 seconds so long-lived credentials never enter URLs/logs.
_RESUME_TICKETS: dict[str, dict[str, Any]] = {}
# One-shot browser socket tickets bind a WebSocket upgrade to an existing Join ID
# without exposing that Join ID in the request target.
_SOCKET_TICKETS: dict[str, dict[str, Any]] = {}
# One-shot browser -> native app transfer tickets. These deliberately rotate
# the durable resume credential only after the target executor proves it can
# connect and advertise the workspace tool.
_HANDOFF_TICKETS: dict[str, dict[str, Any]] = {}


def _pair_key(code: str) -> str:
    return hashlib.sha256(str(code or "").strip().upper().encode("utf-8")).hexdigest()


def _resume_key(token: str) -> str:
    return hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()


def _new_resume_token() -> str:
    return secrets.token_urlsafe(32)


def _redis_client():
    try:
        import redis
        client = redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
        client.ping()
        return client
    except Exception:
        return None


def _persist_pair_ticket(item: dict[str, Any], pair_hash: str) -> None:
    """Persist only restart-safe web-pair metadata keyed by SHA-256(code)."""
    client = _redis_client()
    if client is None or not pair_hash:
        return
    expires_at = float(item.get("pair_expires_at") or item.get("expires_at") or 0)
    ttl = int(expires_at - time.time())
    if ttl <= 0:
        return
    payload = {
        "pair_hash": pair_hash,
        "created_at": float(item.get("created_at") or time.time()),
        "expires_at": expires_at,
        "pair_expires_at": expires_at,
        "mode": normalize_workspace_access_mode(item.get("mode")),
        "task": str(item.get("task") or "")[:4000],
        "capabilities": list(item.get("capabilities") or []),
        "helper_connected_at": float(item.get("helper_connected_at") or 0),
        "resume_hash": str(item.get("resume_hash") or ""),
        "lease_id": str(item.get("lease_id") or ""),
        "pair_consumed_at": float(item.get("pair_consumed_at") or 0),
    }
    try:
        client.setex(REDIS_PAIR_PREFIX + pair_hash, max(1, ttl), json.dumps(payload, separators=(",", ":")))
        if payload["resume_hash"]:
            client.setex(REDIS_PENDING_RESUME_PREFIX + payload["resume_hash"], max(1, ttl), pair_hash)
    except Exception:
        pass


def _load_pair_ticket(code: str) -> Optional[dict[str, Any]]:
    """Rehydrate a pre-lease pair ticket after restart without storing its raw code."""
    pair_hash = _pair_key(code)
    client = _redis_client()
    if client is None:
        return None
    try:
        raw = client.get(REDIS_PAIR_PREFIX + pair_hash)
        if not raw:
            return None
        data = json.loads(raw)
        if not secrets.compare_digest(str(data.get("pair_hash") or ""), pair_hash):
            return None
        expires_at = float(data.get("pair_expires_at") or data.get("expires_at") or 0)
        if expires_at <= time.time():
            client.delete(REDIS_PAIR_PREFIX + pair_hash)
            return None
        item = {
            "code": str(code or "").strip().upper(),
            "join_hash": pair_hash,
            "created_at": float(data.get("created_at") or time.time()),
            "expires_at": expires_at,
            "pair_expires_at": expires_at,
            "connection": None,
            "connection_id": None,
            "client_id": "",
            "mode": normalize_workspace_access_mode(data.get("mode")),
            "task": str(data.get("task") or ""),
            "capabilities": list(data.get("capabilities") or []),
            "paired_session_id": None,
            "paired_session_ids": [],
            "resume_hash": str(data.get("resume_hash") or ""),
            "lease_id": str(data.get("lease_id") or ""),
            "pair_consumed_at": float(data.get("pair_consumed_at") or 0),
            "helper_connected_at": float(data.get("helper_connected_at") or 0),
        }
        _WEB_PAIR[pair_hash] = item
        if item["resume_hash"]:
            _RESUME_INDEX[item["resume_hash"]] = pair_hash
        return item
    except Exception:
        return None


def _persist_lease(item: dict[str, Any]) -> None:
    """Persist reconnect metadata, never raw pair/resume credentials."""
    lease_id = str(item.get("lease_id") or "")
    resume_hash = str(item.get("resume_hash") or "")
    if not lease_id or not resume_hash:
        return
    payload = {
        "lease_id": lease_id,
        "resume_hash": resume_hash,
        "join_hash": str(item.get("join_hash") or ""),
        "mode": normalize_workspace_access_mode(item.get("mode")),
        "task": str(item.get("task") or "")[:4000],
        "capabilities": list(item.get("capabilities") or []),
        "paired_session_ids": list(item.get("paired_session_ids") or []),
        "paired_session_id": item.get("paired_session_id"),
        "helper_connected_at": float(item.get("helper_connected_at") or 0),
        "expires_at": float(item.get("expires_at") or (time.time() + LEASE_TTL_SECONDS)),
    }
    client = _redis_client()
    if client is None:
        return
    ttl = max(1, int(payload["expires_at"] - time.time()))
    try:
        client.setex(REDIS_LEASE_PREFIX + lease_id, ttl, json.dumps(payload, separators=(",", ":")))
        client.setex(REDIS_RESUME_PREFIX + resume_hash, ttl, lease_id)
        # Join IDs are one-time bootstrap secrets. Durable reconnects use only
        # the resume credential after the first successful MCP claim.
        if payload["join_hash"]:
            client.delete(REDIS_JOIN_PREFIX + payload["join_hash"])
            client.delete(REDIS_PAIR_PREFIX + payload["join_hash"])
        client.delete(REDIS_PENDING_RESUME_PREFIX + resume_hash)
        for alias in payload["paired_session_ids"]:
            if alias:
                client.setex(REDIS_ALIAS_PREFIX + hashlib.sha256(str(alias).encode("utf-8")).hexdigest(), ttl, lease_id)
    except Exception:
        pass


def _delete_persisted_lease(item: dict[str, Any]) -> None:
    lease_id = str(item.get("lease_id") or "")
    resume_hash = str(item.get("resume_hash") or "")
    if resume_hash:
        _RESUME_INDEX.pop(resume_hash, None)
    client = _redis_client()
    if client is None:
        return
    keys = []
    if lease_id:
        keys.append(REDIS_LEASE_PREFIX + lease_id)
    if resume_hash:
        keys.append(REDIS_RESUME_PREFIX + resume_hash)
        keys.append(REDIS_PENDING_RESUME_PREFIX + resume_hash)
    join_hash = str(item.get("join_hash") or "")
    if join_hash:
        keys.append(REDIS_JOIN_PREFIX + join_hash)
    for alias in item.get("paired_session_ids") or []:
        if alias:
            keys.append(REDIS_ALIAS_PREFIX + hashlib.sha256(str(alias).encode("utf-8")).hexdigest())
    if keys:
        try:
            client.delete(*keys)
        except Exception:
            pass


def _load_lease_by_resume(token: str) -> Optional[dict[str, Any]]:
    resume_hash = _resume_key(token)
    pair_key = _RESUME_INDEX.get(resume_hash)
    if pair_key:
        item = _WEB_PAIR.get(pair_key)
        if item and not _expired(item) and secrets.compare_digest(str(item.get("resume_hash") or ""), resume_hash):
            return item
        # A pair key can retain the original hash in its name after handoff.
        # Never authenticate against an index whose actual credential rotated.
        _RESUME_INDEX.pop(resume_hash, None)
    client = _redis_client()
    if client is None:
        return None
    try:
        lease_id = client.get(REDIS_RESUME_PREFIX + resume_hash)
        if not lease_id:
            # The Helper gets a durable reconnect secret as soon as it registers
            # a waiting share. Rehydrate that pre-claim state without persisting
            # the raw resume token.
            pair_hash = client.get(REDIS_PENDING_RESUME_PREFIX + resume_hash)
            if not pair_hash:
                return None
            raw_pair = client.get(REDIS_PAIR_PREFIX + str(pair_hash))
            if not raw_pair:
                return None
            data = json.loads(raw_pair)
            if not secrets.compare_digest(str(data.get("resume_hash") or ""), resume_hash):
                return None
            expires_at = float(data.get("pair_expires_at") or data.get("expires_at") or 0)
            if expires_at <= time.time() or float(data.get("pair_consumed_at") or 0) > 0:
                return None
            item = {
                "code": "",
                "join_hash": str(pair_hash),
                "created_at": float(data.get("created_at") or time.time()),
                "expires_at": expires_at,
                "pair_expires_at": expires_at,
                "pair_consumed_at": 0,
                "connection": None,
                "connection_id": None,
                "client_id": "",
                "mode": normalize_workspace_access_mode(data.get("mode")),
                "task": str(data.get("task") or ""),
                "capabilities": list(data.get("capabilities") or []),
                "paired_session_id": None,
                "paired_session_ids": [],
                "lease_id": str(data.get("lease_id") or uuid.uuid4().hex),
                "resume_hash": resume_hash,
                "resume_token": str(token),
                "helper_connected_at": float(data.get("helper_connected_at") or 0),
            }
            _WEB_PAIR[str(pair_hash)] = item
            _RESUME_INDEX[resume_hash] = str(pair_hash)
            return item
        raw = client.get(REDIS_LEASE_PREFIX + lease_id)
        if not raw:
            return None
        data = json.loads(raw)
        if not secrets.compare_digest(str(data.get("resume_hash") or ""), resume_hash):
            return None
        now = time.time()
        pair_key = "resume:" + resume_hash
        item = {
            "code": "",
            "created_at": now,
            "expires_at": float(data.get("expires_at") or (now + LEASE_TTL_SECONDS)),
            "pair_expires_at": 0,
            "pair_consumed_at": now,
            "join_hash": str(data.get("join_hash") or ""),
            "connection": None,
            "connection_id": None,
            "client_id": "",
            "mode": normalize_workspace_access_mode(data.get("mode")),
            "task": str(data.get("task") or ""),
            "capabilities": list(data.get("capabilities") or []),
            "paired_session_id": data.get("paired_session_id"),
            "paired_session_ids": list(data.get("paired_session_ids") or []),
            "lease_id": str(data.get("lease_id") or lease_id),
            "resume_hash": resume_hash,
            "resume_token": str(token),
            "helper_connected_at": float(data.get("helper_connected_at") or 0),
        }
        _WEB_PAIR[pair_key] = item
        _RESUME_INDEX[resume_hash] = pair_key
        return item
    except Exception:
        return None


def resolve_resume_token(token: str) -> Optional[dict[str, Any]]:
    item = _load_lease_by_resume(token)
    return dict(item) if item and not _expired(item) else None


def create_workspace_socket_ticket(join_code: str) -> str:
    """Mint a one-shot transport ticket for an existing browser Join ID."""
    normalized = str(join_code or "").strip().upper()
    if not resolve_web_pair_code(normalized):
        raise ValueError("Invalid or expired workspace pairing code")
    now = time.time()
    for key, item in list(_SOCKET_TICKETS.items()):
        if float(item.get("expires_at") or 0) <= now:
            _SOCKET_TICKETS.pop(key, None)
    ticket = _new_code()
    _SOCKET_TICKETS[_pair_key(ticket)] = {
        "join_code": normalized,
        "expires_at": now + SOCKET_TICKET_TTL_SECONDS,
    }
    return ticket


def consume_workspace_socket_ticket(ticket: str) -> str:
    """Consume a browser transport ticket exactly once and return its Join ID."""
    item = _SOCKET_TICKETS.pop(_pair_key(ticket), None)
    if not item or float(item.get("expires_at") or 0) <= time.time():
        return ""
    join_code = str(item.get("join_code") or "").strip().upper()
    return join_code if resolve_web_pair_code(join_code) else ""


def create_workspace_resume_ticket(token: str) -> str:
    if not resolve_resume_token(token):
        raise ValueError("Invalid or expired workspace resume token")
    now = time.time()
    for key, item in list(_RESUME_TICKETS.items()):
        if float(item.get("expires_at") or 0) <= now:
            _RESUME_TICKETS.pop(key, None)
    code = _new_code()
    _RESUME_TICKETS[_pair_key(code)] = {
        "resume_token": str(token),
        "expires_at": now + RESUME_TICKET_TTL_SECONDS,
    }
    return code


def consume_workspace_resume_ticket(code: str) -> str:
    item = _RESUME_TICKETS.pop(_pair_key(code), None)
    if not item or float(item.get("expires_at") or 0) <= time.time():
        return ""
    token = str(item.get("resume_token") or "")
    return token if resolve_resume_token(token) else ""


def create_workspace_handoff_ticket(token: str, *, target: str = "app") -> str:
    """Mint a short-lived one-shot code for transferring a lease to another executor.

    The durable resume token never enters the App Link. The ticket is consumed only
    when the target WebSocket connects, and the durable credential is rotated only
    after the target sends ``workspace/share`` successfully.
    """
    item = _load_lease_by_resume(token)
    if not item or _expired(item):
        raise ValueError("Invalid or expired workspace resume token")
    now = time.time()
    for key, ticket in list(_HANDOFF_TICKETS.items()):
        if float(ticket.get("expires_at") or 0) <= now:
            _HANDOFF_TICKETS.pop(key, None)
    code = _new_code()
    _HANDOFF_TICKETS[_pair_key(code)] = {
        "resume_token": str(token),
        "lease_id": str(item.get("lease_id") or ""),
        "source_connection_id": item.get("connection_id"),
        "target": str(target or "app")[:64],
        "expires_at": now + HANDOFF_TICKET_TTL_SECONDS,
    }
    return code


def consume_workspace_handoff_ticket(code: str) -> dict[str, Any]:
    """Consume a handoff code exactly once without rotating credentials yet."""
    item = _HANDOFF_TICKETS.pop(_pair_key(code), None)
    if not item or float(item.get("expires_at") or 0) <= time.time():
        return {}
    token = str(item.get("resume_token") or "")
    lease = _load_lease_by_resume(token)
    if not lease or _expired(lease):
        return {}
    if str(item.get("lease_id") or "") and str(lease.get("lease_id") or "") != str(item.get("lease_id") or ""):
        return {}
    return dict(item)


def _rotate_workspace_resume_token(item: dict[str, Any]) -> str:
    """Invalidate the previous durable browser credential and mint a new owner token."""
    old_hash = str(item.get("resume_hash") or "")
    key = _RESUME_INDEX.get(old_hash) if old_hash else None
    if not key:
        for candidate_key, candidate in _WEB_PAIR.items():
            if candidate is item:
                key = candidate_key
                break
    new_token = _new_resume_token()
    new_hash = _resume_key(new_token)
    if old_hash:
        _RESUME_INDEX.pop(old_hash, None)
        client = _redis_client()
        if client is not None:
            try:
                client.delete(REDIS_RESUME_PREFIX + old_hash)
            except Exception:
                pass
    item["resume_hash"] = new_hash
    item["resume_token"] = new_token
    if key:
        _RESUME_INDEX[new_hash] = key
    return new_token


def complete_workspace_handoff(
    handoff: dict[str, Any], connection: Any, *, mode: str, task: str = "",
    capabilities: list[str] | None = None,
) -> dict[str, Any]:
    """Atomically move executor ownership to a target connection and rotate resume auth."""
    token = str(handoff.get("resume_token") or "")
    item = _load_lease_by_resume(token)
    if not item or _expired(item):
        raise ValueError("Invalid or expired workspace handoff")
    expected_lease = str(handoff.get("lease_id") or "")
    if expected_lease and str(item.get("lease_id") or "") != expected_lease:
        raise ValueError("Workspace handoff lease changed")

    previous_connection = item.get("connection") if _connection_live(item) else None
    aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
    legacy = str(item.get("paired_session_id") or "")
    if legacy:
        aliases.add(legacy)
    normalized_mode = normalize_workspace_access_mode(mode)
    if normalize_workspace_access_mode(item.get("mode")) != "write":
        normalized_mode = "read_only"
    now = time.time()
    new_resume_token = _rotate_workspace_resume_token(item)
    key = _RESUME_INDEX.get(str(item.get("resume_hash") or ""))
    if not key:
        raise ValueError("Workspace handoff lease is unavailable")
    item.update({
        "connection": connection,
        "connection_id": id(connection),
        "client_id": str(getattr(connection, "client_id", "")),
        "mode": normalized_mode,
        "task": str(task or item.get("task") or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities if capabilities is not None else (item.get("capabilities") or [])) if str(x)}),
        "expires_at": now + LEASE_TTL_SECONDS,
        "helper_connected_at": now,
        "paired_session_ids": sorted(aliases),
    })
    result = None
    for alias in sorted(aliases):
        bound = bind_workspace(
            alias, connection, mode=normalized_mode, task=item["task"],
            capabilities=item["capabilities"], reconnect_pair_key=key,
            lease_id=str(item.get("lease_id") or uuid.uuid4().hex),
        )
        result = result or bound
    _persist_lease(item)
    result = result or {
        "session_id": "", "connection": connection, "mode": normalized_mode,
        "task": item["task"], "capabilities": list(item["capabilities"]),
        "lease_id": str(item.get("lease_id") or ""), "reconnect_pair_key": key,
    }
    result["resume_token"] = new_resume_token
    result["previous_connection"] = previous_connection
    result["handoff_target"] = str(handoff.get("target") or "app")
    return result



def _new_code() -> str:
    # 96 random bits, grouped for copy/paste/readability.
    raw = secrets.token_hex(12).upper()
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def _expired(item: dict[str, Any] | None) -> bool:
    return not item or float(item.get("expires_at") or 0) <= time.time()


def normalize_workspace_access_mode(mode: str | None) -> str:
    """Canonical permission mode for browser-selected local workspaces."""
    value = str(mode or "").strip().lower().replace("-", "_")
    return "write" if value in {"write", "readwrite", "read_write"} else "read_only"


def _connection_live(item: dict[str, Any] | None) -> bool:
    if not item:
        return False
    connection = item.get("connection")
    return bool(
        connection is not None
        and not bool(getattr(connection, "closed", True))
        and id(connection) == item.get("connection_id")
    )


def create_web_pair_code() -> str:
    """Create a fresh browser-first pairing code after local folder selection."""
    _cleanup_web_pairs()
    if len(_WEB_PAIR) >= MAX_WEB_PAIR_TICKETS:
        oldest = min(_WEB_PAIR, key=lambda key: float(_WEB_PAIR[key].get("created_at") or 0))
        _WEB_PAIR.pop(oldest, None)
    now = time.time()
    code = _new_code()
    pair_hash = _pair_key(code)
    _WEB_PAIR[pair_hash] = {
        "code": code,
        "join_hash": pair_hash,
        "created_at": now,
        "expires_at": now + PAIR_TTL_SECONDS,
        "pair_expires_at": now + PAIR_TTL_SECONDS,
        "connection": None,
        "connection_id": None,
        "client_id": "",
        "mode": "read_only",
        "task": "",
        "paired_session_id": None,
        "paired_session_ids": [],
        "resume_hash": "",
        "pair_consumed_at": 0,
    }
    _persist_pair_ticket(_WEB_PAIR[pair_hash], pair_hash)
    return code


def _load_lease_by_join_code(code: str) -> Optional[dict[str, Any]]:
    join_hash = _pair_key(code)
    item = _WEB_PAIR.get(join_hash)
    if item and not _expired(item) and not float(item.get("pair_consumed_at") or 0):
        return item
    # Consumed Join IDs never become reconnect credentials. Redis rehydrates
    # only still-pending pair tickets; durable leases resolve by resume token.
    return _load_pair_ticket(code)


def resolve_web_pair_code(code: str) -> Optional[dict[str, Any]]:
    key = _pair_key(code)
    item = _load_lease_by_join_code(code) or _WEB_PAIR.get(key)
    if _expired(item) or float(item.get("pair_consumed_at") or 0) > 0 or float(item.get("pair_expires_at") or item.get("expires_at") or 0) <= time.time():
        return None
    if item.get("join_hash"):
        if not secrets.compare_digest(str(item.get("join_hash")), key):
            return None
    elif not secrets.compare_digest(str(item.get("code") or ""), str(code or "").strip().upper()):
        return None
    return dict(item)


def register_waiting_workspace(code: str, connection: Any, *, mode: str, task: str = "", capabilities: list[str] | None = None) -> dict[str, Any]:
    """Attach a local helper to a web-created code without binding an MCP session yet."""
    key = _pair_key(code)
    item = _WEB_PAIR.get(key) or _load_pair_ticket(code)
    if _expired(item):
        _WEB_PAIR.pop(key, None)
        raise ValueError("Invalid or expired workspace pairing code")
    if float(item.get("pair_consumed_at") or 0) > 0:
        raise ValueError("Workspace pairing code has already been used")
    if item.get("join_hash"):
        if not secrets.compare_digest(str(item.get("join_hash")), key):
            raise ValueError("Invalid workspace pairing code")
    elif not secrets.compare_digest(str(item.get("code") or ""), str(code or "").strip().upper()):
        raise ValueError("Invalid workspace pairing code")
    existing = item.get("connection")
    if existing is not None and not bool(getattr(existing, "closed", True)) and id(existing) != id(connection):
        raise ValueError("Pairing code is already used by another live workspace helper")
    normalized_mode = normalize_workspace_access_mode(mode)
    resume_token = str(item.get("resume_token") or "")
    if not str(item.get("resume_hash") or ""):
        resume_token = _new_resume_token()
        item["resume_hash"] = _resume_key(resume_token)
        item["resume_token"] = resume_token
        item["lease_id"] = str(item.get("lease_id") or uuid.uuid4().hex)
        _RESUME_INDEX[item["resume_hash"]] = key
    item.update({
        "connection": connection,
        "connection_id": id(connection) if connection is not None else None,
        "client_id": str(getattr(connection, "client_id", "")) if connection is not None else "",
        "mode": normalized_mode,
        "task": str(task or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities or []) if str(x)}),
        "helper_connected_at": time.time(),
    })
    _persist_pair_ticket(item, key)
    return {
        "connected": True,
        "waiting_for_session": True,
        "client_id": item["client_id"],
        "mode": normalized_mode,
        "task": item["task"],
        "capabilities": list(item.get("capabilities") or []),
        "expires_at": item["expires_at"],
        "resume_token": resume_token,
    }


def promote_session_pair_to_web_lease(
    code: str, session_id: str, connection: Any, *, mode: str, task: str = "",
    capabilities: list[str] | None = None,
) -> dict[str, Any]:
    """Promote a legacy session-first pairing into a durable workspace lease.

    The bootstrap code is consumed by this promotion. All reconnects use the
    server-issued resume credential instead of reusing the pair code.
    """
    resolved = resolve_pair_code(code)
    if resolved != session_id:
        raise ValueError("Invalid or expired session pairing code")
    key = _pair_key(code)
    normalized_mode = normalize_workspace_access_mode(mode)
    now = time.time()
    lease_id = uuid.uuid4().hex
    resume_token = _new_resume_token()
    resume_hash = _resume_key(resume_token)
    _WEB_PAIR[key] = {
        "code": str(code).strip().upper(),
        "created_at": now,
        "expires_at": now + LEASE_TTL_SECONDS,
        "pair_expires_at": 0,
        "pair_consumed_at": now,
        "join_hash": key,
        "connection": connection,
        "connection_id": id(connection),
        "client_id": str(getattr(connection, "client_id", "")),
        "mode": normalized_mode,
        "task": str(task or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities or []) if str(x)}),
        "paired_session_id": session_id,
        "paired_session_ids": [session_id],
        "lease_id": lease_id,
        "resume_hash": resume_hash,
        "resume_token": resume_token,
        "helper_connected_at": now,
    }
    _RESUME_INDEX[resume_hash] = key
    _persist_lease(_WEB_PAIR[key])
    pair = _SESSION_PAIR.pop(session_id, None)
    if pair:
        _PAIR_INDEX.pop(key, None)
    binding = bind_workspace(
        session_id, connection, mode=normalized_mode, task=task, capabilities=capabilities,
        reconnect_pair_key=key, lease_id=lease_id,
    )
    binding["resume_token"] = resume_token
    return binding


def _notify_workspace_paired(connection: Any, binding: dict[str, Any]) -> None:
    if connection is None or bool(getattr(connection, "closed", True)):
        return
    websocket = getattr(connection, "websocket", None)
    if websocket is None:
        return
    payload = {
        "jsonrpc": "2.0",
        "method": "workspace/paired",
        "params": {
            "ok": True,
            "state": "ready",
            "lease_id": str(binding.get("lease_id") or ""),
            "access_mode": str(binding.get("mode") or "read_only"),
            "mode": str(binding.get("mode") or "read_only"),
            "capabilities": list(binding.get("capabilities") or []),
            "resume_token": str(binding.get("resume_token") or ""),
        },
    }
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        loop.create_task(websocket.send_json(payload))
    except Exception:
        pass


def claim_waiting_workspace(code: str, session_id: str) -> dict[str, Any]:
    """Authorize one MCP session alias for the browser workspace lease.

    Possession of the high-entropy pairing code authorizes exactly one claim.
    Reconnects and later MCP transport handoffs use the durable resume credential,
    never the Join ID again.
    """
    key = _pair_key(code)
    item = _load_lease_by_join_code(code) or _WEB_PAIR.get(key)
    if _expired(item) or float((item or {}).get("pair_expires_at") or (item or {}).get("expires_at") or 0) <= time.time():
        raise ValueError("Invalid or expired workspace pairing code")
    if float((item or {}).get("pair_consumed_at") or 0) > 0:
        raise ValueError("Workspace pairing code has already been used")
    if item.get("join_hash"):
        if not secrets.compare_digest(str(item.get("join_hash") or ""), key):
            raise ValueError("Invalid workspace pairing code")
    elif not secrets.compare_digest(str(item.get("code") or ""), str(code or "").strip().upper()):
        raise ValueError("Invalid workspace pairing code")
    connection = item.get("connection")
    resume_token = str(item.get("resume_token") or "")
    if not str(item.get("resume_hash") or ""):
        resume_token = _new_resume_token()
        item["resume_hash"] = _resume_key(resume_token)
        item["resume_token"] = resume_token
        _RESUME_INDEX[item["resume_hash"]] = key
    item["join_hash"] = key
    aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
    legacy = str(item.get("paired_session_id") or "")
    if legacy:
        aliases.add(legacy)

    # One MCP session may own only one Helper/workspace lease at a time. A fresh
    # valid pairing code explicitly replaces a previous lease for this session,
    # including an offline/suspended lease restored from Redis. Without this,
    # an older Helper can later resume and reclaim the same MCP session after the
    # user has paired a different device.
    current = get_workspace_lease(session_id)
    if current:
        clear_session(session_id)

    if not _connection_live(item):
        # The pairing code itself is the authorization. Once a browser has
        # registered this ticket at least once, an MCP client may claim it even
        # if mobile backgrounding suspended the physical WebSocket milliseconds
        # earlier. This removes the browser->chat app-switch timing race. The
        # resulting lease is explicitly suspended until the same browser code
        # reconnects; no local tool can execute while connection is None.
        if not item.get("helper_connected_at"):
            raise RuntimeError("Local workspace browser has not connected for this code yet")
        item["pair_consumed_at"] = time.time()
        item["pair_expires_at"] = 0
        aliases.add(session_id)
        lease_id = str(item.get("lease_id") or uuid.uuid4().hex)
        item["paired_session_id"] = session_id
        item["paired_session_ids"] = sorted(aliases)
        item["lease_id"] = lease_id
        item["expires_at"] = time.time() + LEASE_TTL_SECONDS
        binding = bind_workspace(
            session_id, None,
            mode=str(item.get("mode") or "read_only"),
            task=str(item.get("task") or ""),
            capabilities=list(item.get("capabilities") or []),
            reconnect_pair_key=key,
            lease_id=lease_id,
        )
        _persist_lease(item)
        if resume_token:
            binding["resume_token"] = resume_token
        _notify_workspace_paired(connection, binding)
        return binding

    item["pair_consumed_at"] = time.time()
    item["pair_expires_at"] = 0
    aliases.add(session_id)
    lease_id = str(item.get("lease_id") or uuid.uuid4().hex)
    item["paired_session_id"] = session_id
    item["paired_session_ids"] = sorted(aliases)
    item["lease_id"] = lease_id
    item["expires_at"] = time.time() + LEASE_TTL_SECONDS
    binding = bind_workspace(
        session_id, connection,
        mode=str(item.get("mode") or "read_only"),
        task=str(item.get("task") or ""),
        capabilities=list(item.get("capabilities") or []),
        reconnect_pair_key=key,
        lease_id=lease_id,
    )
    _persist_lease(item)
    if resume_token:
        binding["resume_token"] = resume_token
    _notify_workspace_paired(connection, binding)
    return binding


def claim_workspace_with_resume_token(token: str, session_id: str) -> dict[str, Any]:
    """Attach a new MCP transport identity to a persisted workspace lease."""
    item = _load_lease_by_resume(token)
    if not item or _expired(item):
        raise ValueError("Invalid or expired workspace resume token")
    key = _RESUME_INDEX.get(str(item.get("resume_hash") or ""))
    if not key:
        raise ValueError("Workspace lease is unavailable")
    aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
    aliases.add(session_id)
    item["paired_session_ids"] = sorted(aliases)
    item["paired_session_id"] = session_id
    item["expires_at"] = time.time() + LEASE_TTL_SECONDS
    connection = item.get("connection") if _connection_live(item) else None
    binding = bind_workspace(
        session_id, connection,
        mode=str(item.get("mode") or "read_only"),
        task=str(item.get("task") or ""),
        capabilities=list(item.get("capabilities") or []),
        reconnect_pair_key=key, lease_id=str(item.get("lease_id") or uuid.uuid4().hex),
    )
    _persist_lease(item)
    # The caller already proved possession of this token. Returning it makes
    # rebind/status flows idempotent without persisting the raw secret in the
    # session binding itself.
    binding["resume_token"] = str(token)
    return binding


def reconnect_workspace_with_resume_token(token: str, connection: Any, *, mode: str, task: str = "", capabilities: list[str] | None = None) -> dict[str, Any]:
    """Reconnect a browser executor using the durable lease handoff token."""
    item = _load_lease_by_resume(token)
    if not item or _expired(item):
        raise ValueError("Invalid or expired workspace resume token")
    key = _RESUME_INDEX.get(str(item.get("resume_hash") or ""))
    if not key:
        raise ValueError("Workspace lease is unavailable")
    aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
    legacy = str(item.get("paired_session_id") or "")
    if legacy:
        aliases.add(legacy)
    normalized_mode = normalize_workspace_access_mode(mode)
    # A reconnect may not silently escalate a read-only lease.
    stored_mode = normalize_workspace_access_mode(item.get("mode"))
    if stored_mode != "write":
        normalized_mode = "read_only"
    now = time.time()
    item.update({
        "connection": connection, "connection_id": id(connection),
        "client_id": str(getattr(connection, "client_id", "")),
        "mode": normalized_mode, "task": str(task or item.get("task") or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities if capabilities is not None else (item.get("capabilities") or [])) if str(x)}),
        "expires_at": now + LEASE_TTL_SECONDS, "helper_connected_at": now,
        "paired_session_ids": sorted(aliases),
    })
    # Before the one-time Join ID is claimed there are no MCP aliases yet. The
    # Helper may still reconnect with its durable resume secret; keep the pair
    # ticket pending so the user can finish the AI-side claim after an app/tab
    # switch or transient network drop.
    if not aliases and not float(item.get("pair_consumed_at") or 0):
        item["expires_at"] = float(item.get("pair_expires_at") or item.get("expires_at") or now)
        _persist_pair_ticket(item, key)
        return {
            "session_id": "", "connection": connection, "mode": normalized_mode,
            "task": item["task"], "capabilities": list(item["capabilities"]),
            "lease_id": str(item.get("lease_id") or ""), "reconnect_pair_key": key,
            "resume_token": str(token), "waiting_for_session": True,
        }

    result = None
    for alias in sorted(aliases):
        bound = bind_workspace(alias, connection, mode=normalized_mode, task=item["task"], capabilities=item["capabilities"], reconnect_pair_key=key, lease_id=str(item.get("lease_id") or uuid.uuid4().hex))
        result = result or bound
    _persist_lease(item)
    if result is not None:
        result["resume_token"] = str(token)
        result["waiting_for_session"] = False
        return result
    raise ValueError("Workspace lease has no paired MCP session")


def reconnect_web_workspace(code: str, connection: Any, *, mode: str, task: str = "", capabilities: list[str] | None = None) -> dict[str, Any]:
    """Reconnect a browser helper and refresh every authorized MCP alias."""
    key = _pair_key(code)
    item = _load_lease_by_join_code(code) or _WEB_PAIR.get(key)
    if _expired(item):
        _WEB_PAIR.pop(key, None)
        raise ValueError("Invalid or expired workspace pairing code")
    if not secrets.compare_digest(str(item.get("code") or ""), str(code or "").strip().upper()):
        raise ValueError("Invalid workspace pairing code")
    aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
    legacy = str(item.get("paired_session_id") or "")
    if legacy:
        aliases.add(legacy)
    if not aliases:
        raise ValueError("Workspace pairing code has not been paired to an MCP session yet")
    normalized_mode = normalize_workspace_access_mode(mode)
    item.update({
        "connection": connection,
        "connection_id": id(connection),
        "client_id": str(getattr(connection, "client_id", "")),
        "mode": normalized_mode,
        "task": str(task or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities or []) if str(x)}),
        "expires_at": time.time() + LEASE_TTL_SECONDS,
        "helper_connected_at": time.time(),
        "paired_session_ids": sorted(aliases),
    })
    lease_id = str(item.get("lease_id") or uuid.uuid4().hex)
    item["lease_id"] = lease_id
    _persist_lease(item)
    resume_token = str(item.get("resume_token") or "")
    primary = str(item.get("paired_session_id") or next(iter(aliases)))
    result = None
    for alias in sorted(aliases):
        bound = bind_workspace(
            alias, connection, mode=normalized_mode, task=task, capabilities=capabilities,
            reconnect_pair_key=key, lease_id=lease_id,
        )
        if alias == primary:
            result = bound
    if result is None:
        result = bind_workspace(
            primary, connection, mode=normalized_mode, task=task, capabilities=capabilities,
            reconnect_pair_key=key, lease_id=lease_id,
        )
    if resume_token:
        result["resume_token"] = resume_token
    return result


def get_or_create_pair_code(session_id: str) -> str:
    """Legacy session-first pairing retained for compatibility."""
    now = time.time()
    current = _SESSION_PAIR.get(session_id)
    if current and float(current.get("expires_at") or 0) > now:
        return str(current["code"])
    if current:
        _PAIR_INDEX.pop(_pair_key(str(current.get("code") or "")), None)
    code = _new_code()
    _SESSION_PAIR[session_id] = {"code": code, "created_at": now, "expires_at": now + PAIR_TTL_SECONDS}
    _PAIR_INDEX[_pair_key(code)] = session_id
    return code


def resolve_pair_code(code: str) -> Optional[str]:
    """Resolve only the legacy session-first code to a session id."""
    key = _pair_key(code)
    session_id = _PAIR_INDEX.get(key)
    if not session_id:
        return None
    item = _SESSION_PAIR.get(session_id)
    if _expired(item):
        _PAIR_INDEX.pop(key, None)
        if item:
            _SESSION_PAIR.pop(session_id, None)
        return None
    if not secrets.compare_digest(str(item.get("code") or ""), str(code or "").strip().upper()):
        return None
    return session_id


def pair_code_kind(code: str) -> tuple[str, Optional[str]]:
    """Return ('session', session_id), ('web', None), or ('invalid', None)."""
    session_id = resolve_pair_code(code)
    if session_id:
        return "session", session_id
    web = resolve_web_pair_code(code)
    if web:
        paired = str(web.get("paired_session_id") or "")
        return ("reconnect", paired) if paired else ("web", None)
    return "invalid", None


def get_workspace_by_token(token: str | None) -> Optional[dict[str, Any]]:
    """Resolve a legacy workspace token without adding a session alias."""
    if not token:
        return None
    return _binding_for_pair(resolve_web_pair_code(str(token)) or resolve_resume_token(str(token)))


def get_workspace_by_resume_token(token: str | None) -> Optional[dict[str, Any]]:
    """Read an existing lease using its resume credential, without claiming an alias."""
    return _binding_for_pair(resolve_resume_token(str(token))) if token else None


def _binding_for_pair(web: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not web:
        return None
    aliases = [str(x) for x in (web.get("paired_session_ids") or []) if str(x)]
    legacy = str(web.get("paired_session_id") or "")
    if legacy and legacy not in aliases:
        aliases.append(legacy)
    for alias in reversed(aliases):
        binding = get_workspace_lease(alias)
        if binding:
            return binding
    return None


def _detach_session_from_previous_pair(session_id: str, new_pair_key: str | None) -> None:
    """Remove one MCP alias from its old workspace lease before rebinding it.

    Without this, reconnecting an older browser tab could later bind the same
    logical MCP identity back to a stale workspace after the user deliberately
    switched to a new pairing ID.
    """
    current = _SESSION_WORKSPACE.get(session_id)
    if not current and new_pair_key:
        current = _restore_workspace_for_alias(session_id)
    if not current:
        return
    old_pair_key = str(current.get("reconnect_pair_key") or "")
    if not old_pair_key or old_pair_key == str(new_pair_key or ""):
        return
    old_pair = _WEB_PAIR.get(old_pair_key)
    if old_pair is None:
        return
    aliases = {str(x) for x in (old_pair.get("paired_session_ids") or []) if str(x)}
    aliases.discard(session_id)
    old_pair["paired_session_ids"] = sorted(aliases)
    if str(old_pair.get("paired_session_id") or "") == session_id:
        old_pair["paired_session_id"] = next(iter(sorted(aliases)), None)
    # The old lease must also forget the alias durably. Otherwise a process
    # restart or old Helper reconnect can rebind it to the previous device.
    _persist_lease(old_pair)


def bind_workspace(
    session_id: str, connection: Any, *, mode: str, task: str = "",
    capabilities: list[str] | None = None, reconnect_pair_key: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    normalized_mode = normalize_workspace_access_mode(mode)
    _detach_session_from_previous_pair(session_id, reconnect_pair_key)
    binding = {
        "session_id": session_id,
        "connection": connection,
        "connection_id": id(connection) if connection is not None else None,
        "client_id": str(getattr(connection, "client_id", "")) if connection is not None else "",
        "mode": normalized_mode,
        "task": str(task or "")[:4000],
        "capabilities": sorted({str(x) for x in (capabilities or []) if str(x)}),
        "reconnect_pair_key": reconnect_pair_key,
        "lease_id": str(lease_id or uuid.uuid4().hex),
        "transport_active": True,
        "reconnect_until": time.time() + LEASE_TTL_SECONDS if reconnect_pair_key else 0,
        "bound_at": time.time(),
    }
    _SESSION_WORKSPACE[session_id] = binding
    if reconnect_pair_key:
        pair_item = _WEB_PAIR.get(reconnect_pair_key)
        if pair_item is not None:
            pair_item["lease_id"] = binding["lease_id"]
            pair_item["paired_session_id"] = session_id
            aliases = {str(x) for x in (pair_item.get("paired_session_ids") or []) if str(x)}
            aliases.add(session_id)
            pair_item["paired_session_ids"] = sorted(aliases)
            pair_item["expires_at"] = time.time() + LEASE_TTL_SECONDS
            _persist_lease(pair_item)
    pair = _SESSION_PAIR.pop(session_id, None)
    if pair:
        _PAIR_INDEX.pop(_pair_key(str(pair.get("code") or "")), None)
    return dict(binding)


def get_workspace(session_id: str | None) -> Optional[dict[str, Any]]:
    if not session_id:
        return None
    item = _SESSION_WORKSPACE.get(session_id)
    if not item:
        return None
    connection = item.get("connection")
    if connection is None or bool(getattr(connection, "closed", True)) or id(connection) != item.get("connection_id"):
        if float(item.get("reconnect_until") or 0) > time.time():
            return None
        _SESSION_WORKSPACE.pop(session_id, None)
        return None
    return dict(item)


def _restore_workspace_for_alias(session_id: str) -> Optional[dict[str, Any]]:
    client = _redis_client()
    if client is None:
        return None
    try:
        alias_key = REDIS_ALIAS_PREFIX + hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()
        lease_id = client.get(alias_key)
        if not lease_id:
            # Backward compatibility for leases persisted before alias indexes
            # existed: do one bounded Redis scan, then cache the discovered map.
            scanned = 0
            for key in client.scan_iter(match=REDIS_LEASE_PREFIX + "*", count=100):
                scanned += 1
                if scanned > MAX_WEB_PAIR_TICKETS:
                    break
                candidate_raw = client.get(key)
                if not candidate_raw:
                    continue
                try:
                    candidate = json.loads(candidate_raw)
                except Exception:
                    continue
                aliases = {str(x) for x in (candidate.get("paired_session_ids") or []) if str(x)}
                legacy = str(candidate.get("paired_session_id") or "")
                if legacy:
                    aliases.add(legacy)
                if str(session_id) in aliases:
                    lease_id = str(candidate.get("lease_id") or str(key).removeprefix(REDIS_LEASE_PREFIX))
                    ttl = max(1, int(float(candidate.get("expires_at") or 0) - time.time()))
                    client.setex(alias_key, ttl, lease_id)
                    break
        if not lease_id:
            return None
        raw = client.get(REDIS_LEASE_PREFIX + str(lease_id))
        if not raw:
            return None
        data = json.loads(raw)
        now = time.time()
        if float(data.get("expires_at") or 0) <= now:
            return None
        # The alias index is only an optimization. A revoked alias can still
        # have a stale Redis index when other aliases retain the lease.
        aliases = {str(x) for x in (data.get("paired_session_ids") or []) if str(x)}
        legacy = str(data.get("paired_session_id") or "")
        if legacy:
            aliases.add(legacy)
        if str(session_id) not in aliases:
            return None
        resume_hash = str(data.get("resume_hash") or "")
        pair_key = _RESUME_INDEX.get(resume_hash) or ("resume:" + resume_hash if resume_hash else "")
        existing = _WEB_PAIR.get(pair_key)
        if existing is None:
            # Reuse an existing in-process lease regardless of its storage key.
            # A conflicting/rotated credential must never create a second pair.
            matching = [(key, item) for key, item in _WEB_PAIR.items()
                        if str(item.get("lease_id") or "") == str(data.get("lease_id") or lease_id)]
            if len(matching) > 1:
                return None
            if matching:
                pair_key, existing = matching[0]
        if existing and str(existing.get("lease_id") or "") != str(data.get("lease_id") or lease_id):
            return None
        if existing:
            # During handoff the in-memory token can already be rotated while
            # the previous persisted alias record is being replaced.
            if not secrets.compare_digest(str(existing.get("resume_hash") or ""), resume_hash):
                return None
            # Redis confirmed both alias membership and lease identity above.
            # Reconcile the membership, not the live executor or local grants.
            existing["paired_session_ids"] = sorted(aliases)
            existing["paired_session_id"] = legacy if legacy in aliases else next(iter(sorted(aliases)), None)
        item = existing or {
            "code": "",
            "created_at": now,
            "expires_at": float(data.get("expires_at") or (now + LEASE_TTL_SECONDS)),
            "pair_expires_at": 0,
            "pair_consumed_at": now,
            "join_hash": str(data.get("join_hash") or ""),
            "connection": None,
            "connection_id": None,
            "client_id": "",
            "mode": normalize_workspace_access_mode(data.get("mode")),
            "task": str(data.get("task") or ""),
            "capabilities": list(data.get("capabilities") or []),
            "paired_session_id": data.get("paired_session_id"),
            "paired_session_ids": list(data.get("paired_session_ids") or []),
            "lease_id": str(data.get("lease_id") or lease_id),
            "resume_hash": resume_hash,
            "helper_connected_at": float(data.get("helper_connected_at") or 0),
        }
        if pair_key:
            _WEB_PAIR[pair_key] = item
            _RESUME_INDEX[resume_hash] = pair_key
        connection = item.get("connection") if _connection_live(item) else None
        binding = {
            "session_id": str(session_id),
            "connection": connection,
            "connection_id": id(connection) if connection is not None else None,
            "client_id": str(getattr(connection, "client_id", "")) if connection is not None else "",
            "mode": item["mode"],
            "task": item["task"],
            "capabilities": list(item["capabilities"]),
            "reconnect_pair_key": pair_key or None,
            "lease_id": item["lease_id"],
            "transport_active": True,
            "reconnect_until": item["expires_at"],
            "bound_at": now,
        }
        _SESSION_WORKSPACE[str(session_id)] = binding
        return binding
    except Exception:
        return None


def get_workspace_lease(session_id: str | None) -> Optional[dict[str, Any]]:
    """Return the logical workspace lease independently from executor transport state."""
    if not session_id:
        return None
    live = get_workspace(session_id)
    if live:
        live.update({
            "state": "ready", "lease_state": "ready", "connected": True,
            "transport_state": "online", "executor_online": True, "suspended": False,
        })
        return live
    item = _SESSION_WORKSPACE.get(session_id)
    if not item:
        item = _restore_workspace_for_alias(str(session_id))
        live = get_workspace(session_id) if item else None
        if live:
            live.update({
                "state": "ready", "lease_state": "ready", "connected": True,
                "transport_state": "online", "executor_online": True, "suspended": False,
            })
            return live
    if not item:
        return None
    if float(item.get("reconnect_until") or 0) <= time.time():
        _SESSION_WORKSPACE.pop(session_id, None)
        return None
    lease = dict(item)
    lease.update({
        "state": "ready",
        "lease_state": "ready",
        "connected": True,
        "transport_state": "offline",
        "executor_online": False,
        "suspended": False,
        "connection": None,
        "connection_id": None,
    })
    return lease


def mark_transport_detached(session_id: str) -> Optional[dict[str, Any]]:
    """Detach an MCP transport while preserving the browser workspace lease.

    The lease remains reconnectable/re-bindable with its existing secret pairing
    ID. This is deliberately different from ``clear_session``, which revokes it.
    """
    item = _SESSION_WORKSPACE.get(session_id)
    if not item:
        return None
    item["transport_active"] = False
    item["transport_detached_at"] = time.time()
    return dict(item)


def mark_transport_attached(session_id: str) -> Optional[dict[str, Any]]:
    item = _SESSION_WORKSPACE.get(session_id)
    if not item:
        return None
    item["transport_active"] = True
    item.pop("transport_detached_at", None)
    return dict(item)

def suspend_connection(connection: Any) -> None:
    """Keep a paired browser workspace reconnectable with the same pairing ID."""
    now = time.time()
    for session_id, item in list(_SESSION_WORKSPACE.items()):
        if item.get("connection_id") != id(connection):
            continue
        pair_key = str(item.get("reconnect_pair_key") or "")
        if not pair_key:
            _SESSION_WORKSPACE.pop(session_id, None)
            continue
        until = now + LEASE_TTL_SECONDS
        item.update({"connection": None, "connection_id": None, "client_id": "", "suspended_at": now, "reconnect_until": until})
        pair = _WEB_PAIR.get(pair_key)
        if pair:
            pair.update({"connection": None, "connection_id": None, "client_id": "", "expires_at": until})
            _persist_lease(pair)
    for item in _WEB_PAIR.values():
        if item.get("connection_id") == id(connection):
            item.update({"connection": None, "connection_id": None, "client_id": ""})


def unbind_connection(connection: Any) -> None:
    for session_id, item in list(_SESSION_WORKSPACE.items()):
        if item.get("connection_id") == id(connection):
            pair_key = str(item.get("reconnect_pair_key") or "")
            if pair_key:
                pair = _WEB_PAIR.pop(pair_key, None)
                if pair:
                    _delete_persisted_lease(pair)
            _SESSION_WORKSPACE.pop(session_id, None)
    for key, item in list(_WEB_PAIR.items()):
        if item.get("connection_id") == id(connection):
            removed = _WEB_PAIR.pop(key, None)
            if removed:
                _delete_persisted_lease(removed)


def clear_session(session_id: str) -> None:
    pair = _SESSION_PAIR.pop(session_id, None)
    if pair:
        _PAIR_INDEX.pop(_pair_key(str(pair.get("code") or "")), None)
    binding = _SESSION_WORKSPACE.pop(session_id, None)
    pair_key = str((binding or {}).get("reconnect_pair_key") or "")
    if pair_key:
        item = _WEB_PAIR.get(pair_key)
        if item:
            aliases = {str(x) for x in (item.get("paired_session_ids") or []) if str(x)}
            aliases.discard(session_id)
            item["paired_session_ids"] = sorted(aliases)
            if str(item.get("paired_session_id") or "") == session_id:
                item["paired_session_id"] = next(iter(sorted(aliases)), None)
            if not aliases:
                removed = _WEB_PAIR.pop(pair_key, None)
                if removed:
                    _delete_persisted_lease(removed)
            else:
                _persist_lease(item)


def _cleanup_web_pairs() -> None:
    now = time.time()
    for key, item in list(_WEB_PAIR.items()):
        if float(item.get("expires_at") or 0) <= now:
            _WEB_PAIR.pop(key, None)


def workspace_status(session_id: str) -> dict[str, Any]:
    binding = get_workspace_lease(session_id)
    if binding:
        return {
            "state": binding.get("state", "ready"),
            "lease_state": binding.get("lease_state", "ready"),
            "connected": bool(binding.get("connected", True)),
            "transport_state": binding.get("transport_state", "offline"),
            "executor_online": bool(binding.get("executor_online", False)),
            "suspended": False,
            "reconnectable": True,
            "access_mode": binding["mode"],
            "mode": binding["mode"],  # compatibility
            "task": binding.get("task", ""),
            "client_id": binding.get("client_id", ""),
            "lease_id": binding.get("lease_id", ""),
            "transport_active": bool(binding.get("transport_active", True)),
            "capabilities": list(binding.get("capabilities") or []),
            "reconnect_until": float(binding.get("reconnect_until") or 0),
            "persistent_lease": bool(binding.get("reconnect_pair_key")),
        }
    return {
        "state": "unpaired",
        "connected": False,
        "suspended": False,
        "reconnectable": False,
        "setup_url": "https://api.ailinux.me/v1/mcp",
        "procedure": "Open the setup page, choose a local folder, then post its pairing code in this chat.",
    }
