"""
Authentication Middleware for /v1 and /v1/mcp
=============================================

Port-based authentication:
- X-Forwarded-Port: 9100 → Auth required (external via Apache)
- No X-Forwarded-Port → No auth (internal/direct/public endpoints)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .mcp_auth import (
    RESOURCE_METADATA_URL,
    has_query_credential,
    is_valid_token,
    _is_public_guest_mcp_path,
)

logger = logging.getLogger("ailinux.auth.middleware")

# Protected path prefixes
PROTECTED_PREFIXES = ["/v1/", "/v1/mcp", "/mcp", "/docs", "/redoc", "/openapi.json"]

# Public paths (no account auth required). Keep capability-bearing workspace
# endpoints explicit: their pair/resume/handoff credentials are the authorization
# material and must work before a user has an MCP account session.
PUBLIC_PATHS = [
    "/.well-known/",
    "/authorize",
    "/token",
    "/auth/",
    "/v1/auth/",  # Client auth endpoints (login, register)
    "/health",
    "/robots.txt",
    "/tristar/login",
    "/tristar/logout",
    "/static/",
    "/v1/distributed",
    "/v1/mcp/node/support",  # Support-Calls (KI-Support für alle)
    "/v1/client/",  # Client-API (Free-Tier ohne Auth)
]

PUBLIC_EXACT_PATHS = {
    # Public read-only API documentation. The interactive docs themselves do
    # not grant API access; protected operations still require their normal
    # endpoint authentication.
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
    "/openapi.json",
    "/v1/mcp/workspace/pair-ticket",
    "/v1/mcp/workspace/socket-ticket",
    "/v1/mcp/workspace/resume-ticket",
    "/v1/mcp/workspace/handoff-ticket",
    "/v1/mcp/workspace/handoff",
    "/v1/mcp/workspace/android.apk",
    "/v1/mcp/manifest.webmanifest",
    "/v1/mcp/sw.js",
    # Public read-only search surface used by search.ailinux.me.
    "/v1/search/curated",
    "/v1/search/curated/stream",
    "/v1/search/health",
    "/v1/bugs/report",
    "/v1/bugs/health",
    "/v1/sipgate/oauth/callback",
    "/v1/discord-mcp/oauth/callback",  # One-time OAuth state verified by RC1 handler
    # Public Nova demo: intentionally usable without an account. Keep agent
    # sub-routes protected; only the stateless chat endpoint and health check
    # bypass account authentication.
    "/v1/nova/playground",
    "/v1/nova/playground/health",
    "/v1/search/widget/weather",
    "/v1/search/widget/crypto",
    "/v1/search/widget/geo",
    "/v1/pocket/huggingface/search",
    "/v1/pocket/huggingface/recommended",
}

# Routes below do not use an account JWT. They authenticate inside the route
# with the shared WordPress/TriForce internal key. They must bypass only this
# account-auth middleware layer; the endpoint-specific secret check stays mandatory.
INTERNAL_SECRET_PATHS = {
    "/v1/admin/users/entitlements",
    "/v1/users/entitlements",
    "/v1/user/entitlements",
}

# These endpoints perform their own Bearer authentication in the route
# dependency. The outer MCP-auth middleware must not reinterpret an AICoder
# account JWT as an MCP access token before the route can validate it.
# `/v1/mcp` uses `require_mcp_auth`, which intentionally accepts either a
# normal MCP credential or a valid AICoder account JWT.
ROUTE_JWT_AUTH_PATHS = {
    "/v1/tristar/settings/wordpress-keys",  # Single-use WordPress admin proof.
    "/v1/mcp/triforce",  # Dev validates a separate, resource-bound token.
    "/v1/project-memory/sync",
    "/v1/mcp",
    "/v1/mcp/",
}

# Route families that authenticate the AICoder account JWT inside their own
# handlers. Keep the prefix narrow and boundary-aware so similarly named paths
# cannot inherit the bypass accidentally.
ROUTE_JWT_AUTH_PREFIXES = (
    "/v1/discord-mcp",  # RC1 endpoints validate AILinux JWT in their own dependencies
    "/v1/notify-network",
)


# Scoped app keys (X-AILinux-App-Key) authenticate inside the client-chat
# routes with per-app daily budgets; the route fails closed on bad keys.
# The outer account-auth middleware must not block app-key-only callers
# (AI Adventure, AILinux Desktop) before the route can validate the key.
APP_KEY_PATHS = {"/v1/models", "/v1/chat", "/v1/chat/stream"}
APP_KEY_ENV_PREFIXES = ("AI_ADVENTURE", "AILINUX_WEBSITE", "AILINUX_DESKTOP")


def _valid_scoped_app_key(value: str) -> bool:
    if not value:
        return False
    digest = hashlib.sha256(value.encode()).hexdigest()
    for prefix in APP_KEY_ENV_PREFIXES:
        expected = (os.getenv(f"{prefix}_APP_KEY_SHA256") or "").strip().lower()
        if expected and hmac.compare_digest(digest, expected):
            return True
        plain = os.getenv(f"{prefix}_APP_KEY") or ""
        if plain and hmac.compare_digest(
                digest, hashlib.sha256(plain.encode()).hexdigest()):
            return True
    return False

PUBLIC_ASSET_PREFIXES = (
    "/v1/mcp/web/",
    "/v1/mcp/pyodide/",
    "/v1/mcp/helper/",
    "/v1/mcp/workspace/desktop/",
)


def _is_public_path(path: str) -> bool:
    if path in PUBLIC_EXACT_PATHS or path in INTERNAL_SECRET_PATHS:
        return True
    if any(path.startswith(prefix) for prefix in PUBLIC_ASSET_PREFIXES):
        return True
    return any(path.startswith(public) or path == public.rstrip("/") for public in PUBLIC_PATHS)


def _is_mcp_path(path: str) -> bool:
    return (
        path == "/v1/mcp" or path.startswith("/v1/mcp/")
        or path == "/mcp" or path.startswith("/mcp/")
        or path in {"/v1/sse", "/v1/sse/", "/v1/messages", "/v1/messages/"}
    )


# Port that requires authentication (set by Apache for external requests)
AUTH_REQUIRED_PORT = 9100


class AuthMiddleware(BaseHTTPMiddleware):
    """
    Port-based authentication middleware.
    
    - X-Forwarded-Port: 9100 → require auth (external via Apache proxy)
    - No X-Forwarded-Port or other port → bypass (internal/public)
    """

    async def dispatch(self, request: Request, call_next: Callable):
        path = request.url.path
        if path.rstrip("/") in {
            "/v1/mcp/service", "/mcp/claude", "/mcp/codex", "/mcp/gemini",
            "/auth/auto", "/auth/create-token", "/auth/tokens",
        }:
            return JSONResponse({"detail": "Retired. Connect to /v1/mcp/triforce with OAuth."}, 410)

        # Route-owned JWT endpoints validate the account Bearer token in their
        # FastAPI dependency. Do not run that JWT through MCP token validation.
        if path in ROUTE_JWT_AUTH_PATHS or any(
            path == prefix or path.startswith(prefix + "/")
            for prefix in ROUTE_JWT_AUTH_PREFIXES
        ):
            logger.debug("AUTH_DEFER | Path: %s | Method: route_jwt_dependency", path)
            return await call_next(request)

        if path in APP_KEY_PATHS and request.headers.get("x-ailinux-app-key"):
            if _valid_scoped_app_key(request.headers["x-ailinux-app-key"]):
                logger.debug("AUTH_DEFER | Path: %s | Method: scoped_app_key", path)
                return await call_next(request)
            return self._unauthorized_response(request, "Invalid app key")

        # Skip account auth for explicitly public/capability-authenticated paths.
        if _is_public_path(path):
            logger.info("AUTH_SKIP | Path: %s | Matched: public_route", path)
            return await call_next(request)

        # Check if path needs protection
        needs_auth = False
        for prefix in PROTECTED_PREFIXES:
            if path.startswith(prefix) or path == prefix.rstrip("/"):
                needs_auth = True
                break

        if not needs_auth:
            return await call_next(request)

        # === Port-based auth decision ===
        # Apache sets X-Forwarded-Port: 9100 for EXTERNAL requests
        # Public endpoints (like /api/public/search) don't have this header
        forwarded_port_str = request.headers.get("X-Forwarded-Port", "")
        client_ip = request.client.host if request.client else "unknown"
        
        # Parse forwarded port
        forwarded_port = None
        if forwarded_port_str:
            try:
                forwarded_port = int(forwarded_port_str)
            except ValueError:
                pass

        # Headerless direct access is trusted only from the host itself.
        # Docker application containers must not inherit admin access merely by
        # reaching the backend bridge address after a container compromise.
        trusted_internal_clients = {"127.0.0.1", "::1", "172.17.0.1"}
        if forwarded_port != AUTH_REQUIRED_PORT and client_ip in trusted_internal_clients:
            logger.debug(
                "AUTH_OK | IP: %s | X-Fwd-Port: %s | Method: trusted_host_bypass",
                client_ip,
                forwarded_port_str or "none",
            )
            return await call_next(request)

        # External proxy traffic and untrusted direct Docker peers require auth.
        logger.debug(f"AUTH_CHECK | IP: {client_ip} | X-Fwd-Port: {forwarded_port} | Path: {path}")
        
        auth_header = request.headers.get("Authorization", "")

        # Credentials in the URL are rejected, never validated (MCP spec
        # 2026-07-28: Bearer header only). Scoped to MCP paths; other
        # routes may legitimately use token-shaped query parameters.
        if _is_mcp_path(path) and (
            has_query_credential(request) or request.headers.get("x-mcp-token")
        ):
            logger.warning(f"AUTH_FAIL | IP: {client_ip} | Reason: legacy_credential_rejected")
            return self._unauthorized_response(
                request, "Credentials must be sent in the Authorization header"
            )

        # Exact MCP transport endpoints are publishable without credentials.
        # If any credential is supplied, keep the existing validation path so an
        # invalid admin/user credential can never silently become public_guest.
        if (
            _is_public_guest_mcp_path(path)
            and not auth_header.strip()
        ):
            logger.debug(f"AUTH_OK | IP: {client_ip} | X-Fwd-Port: {forwarded_port} | Method: public_guest_passthrough")
            return await call_next(request)

        # Method 1: Bearer Token
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            if is_valid_token(token):
                logger.debug(f"AUTH_OK | IP: {client_ip} | X-Fwd-Port: {forwarded_port} | Method: bearer")
                return await call_next(request)
            else:
                logger.warning(f"AUTH_FAIL | IP: {client_ip} | Reason: invalid_bearer")
                return self._unauthorized_response(request, "Invalid bearer token")

        return self._unauthorized_response(request, "Authentication required")

    def _unauthorized_response(self, request: Request, detail: str) -> JSONResponse:
        """Return 401; MCP paths get an RFC 9728 resource_metadata challenge."""
        if _is_mcp_path(request.url.path):
            challenge = (
                f'Bearer resource_metadata="{RESOURCE_METADATA_URL}", scope="mcp"'
            )
        else:
            challenge = 'Bearer realm="AILinux MCP"'
        return JSONResponse(
            status_code=401,
            content={"detail": detail},
            headers={"WWW-Authenticate": challenge},
        )
