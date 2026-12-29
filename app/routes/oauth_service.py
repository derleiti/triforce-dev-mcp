"""Browser-mediated authorization for the dedicated Dev MCP resource."""

import json
import logging
import os
import re
import secrets
import time
from collections import defaultdict
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from ..services import cimd
from ..services import dev_oauth as auth
from ..utils.mcp_security import client_ip

logger = logging.getLogger("ailinux.oauth")
router = APIRouter(tags=["OAuth 2.0"])
COOKIE = "__Host-triforce-login"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "strict-origin",
    "X-Frame-Options": "DENY",
}
GOOGLE = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=5)
TEMPLATE = Path(__file__).with_name("triforce.html").read_text()
LANDING = """<small>REMOTE SERVER DEV, DEPLOYMENT &amp; INFRASTRUCTURE</small>
<h1>TriForce Dev MCP Orchestrator</h1>
<p>TriForce verbindet KI-Assistenten mit den Entwicklungswerkzeugen und Servern von AILinuX. Über das Model Context Protocol (MCP) kann ein freigegebener Assistent Code prüfen, Tests starten und Deployments auf mehreren Systemen koordinieren.</p>
<section class="grid"><article><small>01 / ANBINDEN</small><h2>Server ins Firmennetz holen</h2><p>Wir planen mit dir die Anmeldung, private Netzwerkverbindungen und Zugriffsrechte. So lassen sich einzelne Linux-Hosts zu einer Serverfarm verbinden.</p></article>
<article><small>02 / ENTWICKELN</small><h2>Projekte über Server hinweg leiten</h2><p>Ein Beispiel aus der Praxis: Code auf dem Entwicklungsserver ändern, auf einem zweiten Host bauen und die Testergebnisse vor der Freigabe gemeinsam prüfen.</p></article>
<article><small>03 / BETREIBEN</small><h2>Eigene Lösungen ausrollen</h2><p>Wir integrieren deinen Code, planen die Absicherung und legen fest, wie Updates, Dienstprüfungen und ein Rollback auf den Zielsystemen ablaufen.</p></article></section>
<h2>Eine eigene Infrastruktur aufbauen?</h2><p>Schreib mir persönlich, welche Systeme du verbinden möchtest und was die KI übernehmen soll.</p><a class="action" href="mailto:admin@ailinux.me?subject=TriForce%20Infrastruktur">Projekt mit Markus besprechen ↗</a>
<section><h2>Für autorisierte Administratoren</h2><p>Im KI-Client einen MCP-Konnektor mit OAuth anlegen und diese Adresse eintragen.</p><code>https://api.ailinux.me/v1/mcp/triforce</code>
<p>Die Verbindung im KI-Client starten, mit Google oder über AILinuX anmelden und den angezeigten Anbieter prüfen. Erst die ausdrückliche Freigabe erteilt den Dev-Zugriff.</p></section>"""
CLIENTS = {
    "https://agent.meta.ai/api/hatch/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://claude.ai/api/mcp/auth_callback",
}


def page(content, nonce=None):
    policy = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self' https:; style-src 'unsafe-inline'"
    if nonce:
        policy += f"; script-src 'nonce-{nonce}' https://accounts.google.com/gsi/; frame-src https://accounts.google.com; connect-src https://accounts.google.com; style-src-elem 'unsafe-inline' https://accounts.google.com"
    return HTMLResponse(
        TEMPLATE.replace("<!--body-->", content),
        headers={**HEADERS, "Content-Security-Policy": policy},
    )


def landing():
    return page(LANDING)


def allowed(uri):
    """Any MCP client may register; owner admin proof + explicit consent gate access.

    Redirect URIs must be HTTPS (loopback HTTP allowed for desktop clients),
    without credentials or fragment. MCP_OAUTH_REDIRECT_URIS, when set,
    restricts registration to that exact list again.
    """
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    if any(c.isspace() or ord(c) < 32 for c in uri):
        return False
    configured = {s.strip() for s in os.getenv("MCP_OAUTH_REDIRECT_URIS", "").split(",") if s.strip()}
    if configured:
        return uri in configured
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(uri)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        return False
    if not host or parts.username or parts.password or parts.fragment:
        return False
    if host in ("api.ailinux.me", "ailinux.me"):
        return False
    if parts.scheme == "https":
        return "." in host
    if parts.scheme == "http":
        return host in ("localhost", "127.0.0.1", "::1")
    return False


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/triforce-oauth")
async def oauth_metadata():
    # One issuer for every discovery variant (root, path-inserted and the
    # /v1 alias): the consent redirect always sends iss=auth.ISSUER
    # (RFC 9207), so metadata advertising a different issuer would make
    # strict clients reject the authorization response as a mix-up.
    # Unprefixed endpoints stay reachable via Apache shims for cached
    # clients, but are no longer advertised here.
    base = auth.ISSUER
    return {
        "issuer": base,
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": base + "/authorize",
        "token_endpoint": base + "/token",
        "registration_endpoint": base + "/register",
        "revocation_endpoint": base + "/revoke",
        "token_endpoint_auth_methods_supported": ["none"],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ["mcp"],
        "client_id_metadata_document_supported": True,
    }


# No root protected-resource document: it would name the Dev resource for
# every resource on this host, so a Workspace MCP client reading it gets a
# resource that does not match its URL (RFC 9728 section 3.3). Only the
# path-specific variants below are served.
@router.get("/.well-known/oauth-protected-resource/v1/mcp/triforce")
@router.get("/triforce-oauth/.well-known/oauth-protected-resource/v1/mcp/triforce")
async def resource_metadata():
    return {
        "resource": auth.RESOURCE,
        "authorization_servers": [auth.ISSUER],
        "scopes_supported": ["mcp"],
    }


@router.post("/register", status_code=201)
async def register(request: Request):
    try:
        body = await request.json()
        (uri,) = body["redirect_uris"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "One registered callback required")
    if (
        not isinstance(body["redirect_uris"], list)
        or not allowed(uri)
        or body.get("token_endpoint_auth_method", "none") != "none"
    ):
        return JSONResponse({"error": "invalid_client_metadata"}, 400)
    return {
        "client_id": "tf-" + auth.digest(uri),
        "client_id_issued_at": int(time.time()),
        "redirect_uris": [uri],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def bind(response, token):
    response.set_cookie(
        COOKIE, token, secure=True, httponly=True, samesite="lax", max_age=300
    )
    return response


def _reject_authorize(reason: str):
    """Log rejection category without parameter values or secrets."""
    logger.warning("authorize_rejected reason=%s", reason)
    raise HTTPException(400, "Invalid authorization request")


@router.get("/authorize")
async def authorize(request: Request):
    q = request.query_params
    # Count occurrences. Identical resource/scope duplicates are tolerated;
    # any other duplicate (identical or differing) is rejected. Differing
    # resource/scope values are also rejected.
    counts = defaultdict(list)
    for key, value in q.multi_items():
        counts[key].append(value)
    for key, values in counts.items():
        if len(values) > 1:
            if key in ("resource", "scope"):
                if len(set(values)) > 1:
                    _reject_authorize("duplicate_param")
                # else: identical, treat as single
            else:
                _reject_authorize("duplicate_param")

    uri = q.get("redirect_uri", "")
    challenge = q.get("code_challenge", "")
    if not allowed(uri):
        _reject_authorize("redirect_not_allowed")
    if q.get("response_type") != "code":
        _reject_authorize("bad_response_type")
    if q.get("scope", "mcp") != "mcp":
        _reject_authorize("bad_scope")
    if not 1 <= len(q.get("state", "")) <= 1024:
        _reject_authorize("bad_state")
    if q.get("resource", auth.RESOURCE) != auth.RESOURCE:
        _reject_authorize("bad_resource")
    if q.get("code_challenge_method") != "S256":
        _reject_authorize("bad_pkce")
    if not re.fullmatch("[a-zA-Z0-9_-]{43}", challenge):
        _reject_authorize("bad_pkce")
    # Cheap parameter checks run before any CIMD fetch, so malformed
    # requests cannot amplify into outbound document requests.
    client_id = q.get("client_id", "")
    client_name = None
    if client_id == "tf-" + auth.digest(uri):
        pass  # Dynamic registration (DCR) fallback, unchanged.
    elif cimd.is_cimd_client_id(client_id):
        try:
            client = await run_in_threadpool(
                cimd.resolve_client, client_id, client_ip(request)
            )
        except cimd.CimdError as error:
            _reject_authorize("cimd_" + error.reason)
        if uri not in client["redirect_uris"]:
            _reject_authorize("cimd_redirect_not_listed")
        client_name = client["client_name"]
    else:
        _reject_authorize("client_id_mismatch")
    if "resource" not in q:
        # Step A: still accepted, only counted for the step-B decision.
        auth.log_missing_resource("authorize", q.get("client_id"))
    nonce = secrets.token_urlsafe(32)
    data = {
        "client_id": client_id,
        "redirect_uri": uri,
        "challenge": challenge,
        "state": q["state"],
        "nonce": nonce,
        "aud": auth.RESOURCE,
    }
    if client_name:
        data["client_name"] = client_name
    cookie = await run_in_threadpool(auth.issue, "pending", data, 300)
    # Google sign-in is looped through WordPress: the Site Kit
    # "Sign in with Google" client ID is authorized for ailinux.me,
    # not necessarily for this API origin. The WP admin session then
    # issues the single-use proof for the wordpress provider below.
    google = (
        '<p><a class="action" href="https://ailinux.me/wp-admin/admin-post.php'
        f'?action=triforce_owner&amp;state={nonce}">Mit Google über AILinuX anmelden</a></p>'
        '<p>Google-Anmeldung läuft über WordPress (Site Kit auf ailinux.me). '
        'Freigegeben wird danach ein WordPress-Administrator oder ein Konto mit der Fähigkeit triforce_contributor.</p>'
    )
    return bind(
        page(
            f"""<small>TRIFORCE DEV MCP</small><h1>Anmelden</h1>
        <p>Client <code>{escape(client_id)}</code></p>
        <p>Rückgabe an <code>{escape(uri)}</code></p>
        {google}"""
        ),
        cookie,
    )


ACCOUNTS = Path(__file__).resolve().parents[2] / "config" / "users.json"


def owner_subject():
    """Only trust an existing Google binding. Never provision via Dev login."""
    pin = os.getenv("TRIFORCE_GOOGLE_SUB", "").strip()
    if pin or not ACCOUNTS.exists():
        return pin
    try:
        user = json.loads(ACCOUNTS.read_text(encoding="utf-8")).get(auth.OWNER, {})
        return str(user.get("google_sub") or "").strip()
    except (OSError, ValueError, AttributeError):
        raise HTTPException(503, "Kontobindung nicht verfügbar")


def google_identity(credential, nonce):
    audience = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    try:
        key = GOOGLE.get_signing_key_from_jwt(credential).key
        claims = jwt.decode(
            credential,
            key,
            algorithms=["RS256"],
            audience=audience,
            issuer=["accounts.google.com", "https://accounts.google.com"],
            options={
                "require": ["exp", "iat", "sub", "nonce", "email"],
                "strict_aud": True,
            },
        )
    except (jwt.PyJWTError, ValueError, TypeError):
        raise HTTPException(403, "Google-Anmeldung fehlgeschlagen")
    pin = owner_subject()
    if (
        not audience
        or claims["nonce"] != nonce
        or claims.get("email_verified") is not True
        or claims["email"] != auth.OWNER
        or not claims["sub"]
        or (claims["sub"] != pin if pin else claims.get("hd") != "ailinux.me")
    ):
        raise HTTPException(403, "Keine Berechtigung")
    return {"email": auth.OWNER, "provider": "google"}


def origin(request, expected):
    if request.headers.get("origin") != expected:
        raise HTTPException(403, "Invalid origin")


@router.post("/authorize/{provider}")
async def login(provider: str, request: Request):
    origin(request, "https://ailinux.me" if provider == "wordpress" else "https://api.ailinux.me")
    form = await request.form()
    pending = await run_in_threadpool(auth.consume, request.cookies.get(COOKIE, ""), "pending")
    nonce = pending.pop("nonce")
    if provider == "wordpress":
        result = await auth.wordpress("exchange", {"proof": form.get("proof", "")})
        if (
            result.get("state") != nonce
            or not result.get("email")
            or not result.get("ticket")
        ):
            raise HTTPException(403, "Ungültige Anmeldung")
        identity = {
            "provider": provider,
            "uid": result["uid"],
            "email": result["email"],
            "ticket": result["ticket"],
            "role": auth.wordpress_role(result),
        }
    elif provider == "google":
        identity = await run_in_threadpool(
            google_identity, form.get("credential", ""), nonce
        )
        identity["role"] = "superadmin"
    else:
        raise HTTPException(400, "Unknown provider")
    csrf = secrets.token_urlsafe(32)
    cookie = await run_in_threadpool(
        auth.issue, "consent",
        dict(**pending, identity=identity, csrf=csrf, role=identity.get("role")), 300,
    )
    from app.services.dev_contributor import is_admin_role

    contributor = is_admin_role(identity.get("role"))
    warning = (
        "Dieser KI-Anbieter erhält Admin-Zugriff auf den Hetzner-Server: WordPress, Flarum, konfigurierte Projekte sowie freigegebene Server-Tools. Zugriff auf zombie-pc, Shell, Vault und Host-Steuerung bleibt Superadmin vorbehalten. Nur freigeben, wenn du diese Verbindung selbst gestartet hast."
        if contributor
        else "Dieser KI-Anbieter erhält erneuerbaren Superadmin-Vollzugriff auf TriForce, einschließlich Shell, Dateien, Serververwaltung und zombie-pc. Nur freigeben, wenn du diese Verbindung selbst gestartet hast."
    )
    allow_label = "Eingeschränkten Zugriff erlauben" if contributor else "Vollzugriff erlauben"
    heading = "Admin-Zugriff erlauben?" if contributor else "Dev-Zugriff erlauben?"
    return bind(
        page(f"""<small>{escape(identity["email"])}</small><h1>{heading}</h1>
        <p>Client{(" " + escape(pending["client_name"])) if pending.get("client_name") else ""} <code>{escape(pending["client_id"])}</code></p>
        <p>Empfänger <code>{escape(pending["redirect_uri"])}</code></p>
        <p>{warning}</p>
        <form method="post" action="/consent"><input type="hidden" name="csrf" value="{csrf}">
        <button name="choice" value="deny">Ablehnen</button> <button name="choice" value="allow">{allow_label}</button></form>"""),
        cookie,
    )


@router.post("/consent")
async def consent(request: Request):
    origin(request, "https://api.ailinux.me")
    form = await request.form()
    data = await run_in_threadpool(auth.consume, request.cookies.get(COOKIE, ""), "consent")
    if form.get("csrf") != data.pop("csrf") or not allowed(data["redirect_uri"]):
        raise HTTPException(403, "Invalid consent")
    query = {"state": data.pop("state"), "iss": auth.ISSUER}
    if form.get("choice") == "allow":
        query["code"] = await run_in_threadpool(auth.issue, "code", data, 60)
    else:
        query["error"] = "access_denied"
    response = RedirectResponse(
        data["redirect_uri"] + "?" + urlencode(query), 303, headers=HEADERS
    )
    response.delete_cookie(COOKIE, secure=True, httponly=True)
    return response


@router.post("/token")
async def token(request: Request):
    form = await request.form()
    if (
        request.headers.get("authorization")
        or "client_secret" in form
        or len(form) != len(form.multi_items())
        or any(not isinstance(value, str) for value in form.values())
        or form.get("scope", "mcp") != "mcp"
    ):
        return JSONResponse({"error": "invalid_request"}, 400, headers=HEADERS)
    if form.get("grant_type") not in ("authorization_code", "refresh_token"):
        return JSONResponse({"error": "unsupported_grant_type"}, 400, headers=HEADERS)
    result = await auth.exchange(form)
    return JSONResponse(
        result or {"error": "invalid_grant"}, 200 if result else 400, headers=HEADERS
    )


@router.post("/revoke")
async def revoke(request: Request):
    form = await request.form()
    value = form.get("token", "")
    if isinstance(value, str) and value:
        await run_in_threadpool(auth.revoke, value)
    return JSONResponse({}, headers=HEADERS)
