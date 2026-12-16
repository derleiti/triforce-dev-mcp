"""Workspace and internal request authentication. Dev OAuth is resource-specific."""

from __future__ import annotations

import os
import logging
import secrets
import json
from pathlib import Path

from app.paths import LOG_DIR, TRISTAR_DIR
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional, Set

from fastapi import HTTPException, Request, status

from ..config import get_settings

# Logger
logger = logging.getLogger("ailinux.auth")

# Log directory
_LOG_DIR = LOG_DIR
_LOG_DIR.mkdir(parents=True, exist_ok=True)

# File handler for auth log
_auth_log_file = _LOG_DIR / "auth.log"
if not any(isinstance(h, logging.FileHandler) and getattr(h, 'baseFilename', '').endswith('auth.log') for h in logger.handlers):
    _file_handler = logging.FileHandler(_auth_log_file)
    _file_handler.setLevel(logging.DEBUG)
    _file_handler.setFormatter(logging.Formatter(
        '%(asctime)s | %(levelname)s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    ))
    logger.addHandler(_file_handler)

# Export
AUTH_ENABLED = True

# Verifizierte/Autorisierte Domains für OAuth und Protected Resources
VERIFIED_DOMAINS = [
    # Externe Domains
    "api.ailinux.me",
    "ailinux.me",
    "search.ailinux.me",
    "repo.ailinux.me",
    # Local Development
    "localhost",
    "127.0.0.1",
    # Docker Internal
    "host.docker.internal",
    "172.17.0.1",   # Docker Bridge Gateway
    "172.19.0.1",   # WordPress Network Gateway
]

# Standard OAuth Issuer URL (extern)
DEFAULT_ISSUER = "https://api.ailinux.me"

# Settings
_settings = get_settings()

MCP_ALLOW_UNAUTHENTICATED_LOCAL = _settings.mcp_allow_unauthenticated_local

# Token Storage (file-based for multi-worker support)
_AUTH_DIR = TRISTAR_DIR / "auth"
_TOKEN_FILE = _AUTH_DIR / "tokens.json"
_PERSISTENT_TOKENS: Dict[str, Dict[str, Any]] = {}


def _ensure_private_auth_dir() -> None:
    """Keep OAuth bearer/code storage inaccessible to other local users."""
    _AUTH_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(_AUTH_DIR, 0o700)


def _open_private_json(path: Path):
    """Open a JSON state file for replacement with mode 0600 from first write."""
    _ensure_private_auth_dir()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")




# Fingerprint (mtime_ns, size) of the token file as of the last successful load.
# Used to skip re-reading an unchanged file on every auth check.
_TOKEN_FILE_STAMP: Optional[tuple] = None


def _load_persistent_tokens(force: bool = False):
    """Load tokens from disk.

    Called on every auth check, so an unchanged file is not re-read and
    re-parsed each time. Any write to the file changes (mtime_ns, size)
    and is picked up on the very next call, so a revoked token still takes
    effect immediately. Pass force=True to bypass the check.
    """
    global _PERSISTENT_TOKENS, _TOKEN_FILE_STAMP
    try:
        if not _TOKEN_FILE.exists():
            return
        st = _TOKEN_FILE.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if not force and stamp == _TOKEN_FILE_STAMP:
            return
        _PERSISTENT_TOKENS = json.loads(_TOKEN_FILE.read_text())
        _TOKEN_FILE_STAMP = stamp
        logger.debug(f"Loaded {len(_PERSISTENT_TOKENS)} persistent tokens")
    except Exception as e:
        _TOKEN_FILE_STAMP = None
        logger.warning(f"Could not load tokens: {e}")










def _save_persistent_tokens():
    """Save service/workspace tokens to disk with private permissions."""
    try:
        with _open_private_json(_TOKEN_FILE) as f:
            json.dump(_PERSISTENT_TOKENS, f, indent=2)
    except Exception as e:
        logger.warning(f"Could not save tokens: {e}")


def is_valid_token(token: str) -> bool:
    """Check if a bearer token is valid."""
    # Check persistent service/workspace tokens
    _load_persistent_tokens()
    if token in _PERSISTENT_TOKENS:
        data = _PERSISTENT_TOKENS[token]
        expires = data.get("expires_at")
        if expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) < datetime.now(timezone.utc):
                    logger.debug(f"Token expired: {token[:8]}...")
                    return False
            except Exception:
                pass
        return True
    return False






def get_token_metadata(token: str) -> Dict[str, Any]:
    """Return trusted server-side metadata for a persistent bearer token."""
    if not token:
        return {}
    _load_persistent_tokens()
    data = _PERSISTENT_TOKENS.get(token)
    return dict(data) if isinstance(data, dict) else {}










def _safe_compare(a: str, b: str) -> bool:
    """Constant-time string comparison."""
    if not a or not b:
        return False
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))




def _unauthorized(detail: str, www_auth: str = "Bearer") -> HTTPException:
    """Return 401 Unauthorized with appropriate WWW-Authenticate header."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": f'{www_auth} realm="AILinux MCP"'},
    )








def _validate_jwt(token: str) -> Optional[Dict[str, Any]]:
    """
    Validate JWT-Token vom /v1/client/login als alternativen MCP-Bearer.
    Returns payload dict bei valid, None bei invalid/expired.
    Lazy-Import um Circular-Imports zu vermeiden.
    """
    try:
        import jwt as _jwt
        from ..routes.client_auth import JWT_SECRET, JWT_ALGORITHM
        return _jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except Exception:
        return None


def _jwt_authority(payload: Dict[str, Any]) -> tuple[str, int, str]:
    """Resolve current organizational authority for an AILinux JWT.

    Subscription/product roles are intentionally ignored. For known human
    accounts we consult current server-side account state so stale JWT claims do
    not silently retain WordPress-derived administrative access.
    """
    user_id = str(payload.get("email") or payload.get("sub") or "").strip().lower()
    try:
        from ..routes.client_auth import USER_REGISTRY, resolve_user_authority
        role, level, source = resolve_user_authority(
            user_id, USER_REGISTRY.get(user_id, {}),
            payload_role=str(payload.get("authority_role") or ""),
        )
        return role.value, int(level), source
    except Exception:
        return "human_member", 20, "fallback"


def _jwt_has_full_mcp_access(payload: Dict[str, Any]) -> bool:
    """Full MCP is reserved for current human owner/admin authority."""
    authority_role, _level, _source = _jwt_authority(payload)
    return authority_role in {"human_owner", "human_admin"}


PUBLIC_GUEST_MCP_PATHS = {
    "/v1/mcp", "/v1/mcp/",
    "/v1/mcp/sse", "/v1/mcp/sse/",
    "/v1/mcp/messages", "/v1/mcp/messages/",
    "/v1/mcp/stream", "/v1/mcp/stream/",
    "/v1/sse", "/v1/sse/", "/v1/messages", "/v1/messages/",
    "/mcp", "/mcp/", "/mcp/sse", "/mcp/sse/",
}


def _is_public_guest_mcp_path(path: str) -> bool:
    return str(path or "") in PUBLIC_GUEST_MCP_PATHS


async def require_mcp_auth(request: Request) -> str:
    """
    Unified MCP authentication.

    Existing credentials retain their normal authorization semantics. Exact MCP
    transport endpoints also permit a credential-less ``public_guest`` profile;
    this profile never receives ``internal_full`` and remains subject to the
    external MCP allowlist plus session-scoped local-workspace routing.
    """
    client_ip = request.client.host if request.client else "unknown"
    auth_header = request.headers.get("Authorization", "")
    query_token = ""
    if os.environ.get("ALLOW_QUERY_TOKEN_AUTH") == "1":
        query_token = (
            request.query_params.get("access_token")
            or request.query_params.get("mcp_token")
            or request.query_params.get("token")
            or ""
        ).strip()
    
    forwarded_port = request.headers.get("X-Forwarded-Port", "")
    forwarded_for = request.headers.get("X-Forwarded-For", "")

    if (
        MCP_ALLOW_UNAUTHENTICATED_LOCAL
        and client_ip in {"127.0.0.1", "::1"}
        and not forwarded_for
        and not forwarded_port
    ):
        request.state.mcp_auth_user = "internal"
        request.state.mcp_auth_method = "explicit-local-bypass"
        request.state.mcp_auth_full_access = True
        logger.warning("AUTH_LOCAL_BYPASS | IP: %s | explicitly enabled", client_ip)
        return "internal"

    logger.debug(
        "AUTH_CHECK | IP: %s | X-Fwd-Port: %s | X-Fwd-For: %s",
        client_ip, forwarded_port or "none", forwarded_for or "none",
    )

    # No credentials on the canonical MCP transport means public guest. Never
    # downgrade invalid/partial credentials to guest: if a credential was sent,
    # the normal authentication branches below must validate it.
    x_mcp_token = request.headers.get("X-MCP-Token", "").strip()
    has_credentials = bool(auth_header.strip() or query_token or x_mcp_token)
    # Exact public MCP transport paths support the full transport lifecycle,
    # including DELETE. The high-entropy Mcp-Session-Id remains the capability
    # used by the delete route; service/admin paths are not in this allowlist.
    if (
        not has_credentials
        and _is_public_guest_mcp_path(request.url.path)
    ):
        request.state.mcp_auth_user = "public_guest"
        request.state.mcp_auth_method = "public_guest"
        request.state.mcp_auth_full_access = False
        request.state.mcp_auth_client_id = None
        request.state.mcp_workspace_subject = None
        logger.debug("AUTH_OK | IP: %s | Method: public_guest", client_ip)
        return "public_guest"
    
    # Method 0: query parameter fallback for MCP clients that drop headers
    if query_token:
        if is_valid_token(query_token):
            metadata = get_token_metadata(query_token)
            request.state.mcp_auth_user = str(metadata.get("user") or "oauth_client")
            request.state.mcp_auth_method = "query"
            request.state.mcp_auth_full_access = False  # legacy token scopes grant no Dev access
            request.state.mcp_auth_client_id = metadata.get("client_id")
            request.state.mcp_workspace_subject = metadata.get("workspace_subject")
            logger.debug(
                "AUTH_OK | IP: %s | Method: query-param | FullAccess: %s",
                client_ip, request.state.mcp_auth_full_access,
            )
            return "oauth_client"
        logger.warning(f"AUTH_FAIL | IP: {client_ip} | Reason: invalid_query_param")
        raise _unauthorized("Invalid query credential")

    # Method 1: Bearer Token
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if is_valid_token(token):
            metadata = get_token_metadata(token)
            request.state.mcp_auth_user = str(metadata.get("user") or "oauth_client")
            request.state.mcp_auth_method = "bearer"
            request.state.mcp_auth_full_access = False  # legacy token scopes grant no Dev access
            request.state.mcp_auth_client_id = metadata.get("client_id")
            request.state.mcp_workspace_subject = metadata.get("workspace_subject")
            logger.debug(
                "AUTH_OK | IP: %s | Method: bearer | FullAccess: %s",
                client_ip, request.state.mcp_auth_full_access,
            )
            return "oauth_client"
        # JWT Bridge: Akzeptiere JWTs vom /v1/client/login als gültige MCP-Bearer
        jwt_payload = _validate_jwt(token)
        if jwt_payload:
            user = jwt_payload.get("email") or jwt_payload.get("sub") or "jwt_user"
            request.state.mcp_auth_user = user
            request.state.mcp_auth_method = "jwt"
            authority_role, authority_level, authority_source = _jwt_authority(jwt_payload)
            request.state.mcp_authority_role = authority_role
            request.state.mcp_authority_level = authority_level
            request.state.mcp_authority_source = authority_source
            request.state.mcp_auth_full_access = not _is_public_guest_mcp_path(request.url.path) and authority_role in {"human_owner", "human_admin"}
            request.state.mcp_auth_client_id = jwt_payload.get("client_id")
            request.state.mcp_workspace_subject = None
            logger.debug(
                "AUTH_OK | IP: %s | Method: jwt | User: %s | FullAccess: %s",
                client_ip, user, request.state.mcp_auth_full_access,
            )
            return user
        logger.warning(f"AUTH_FAIL | IP: {client_ip} | Reason: invalid_bearer")
        raise _unauthorized("Invalid bearer token")
    
    # No auth provided outside the exact public MCP transport allowlist.
    logger.warning("AUTH_FAIL | IP: %s | Reason: no_credentials", client_ip)
    raise _unauthorized("Authentication required")




# ============================================================================
# Initialize on module load
# ============================================================================

_load_persistent_tokens()
logger.info(f"MCP Auth initialized | Service tokens loaded: {len(_PERSISTENT_TOKENS)}")
