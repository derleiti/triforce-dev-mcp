"""Private, single-issuer OAuth store. Every worker on this host uses one SQLite file."""

import base64
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool


async def wordpress(action, payload):
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(
                "https://ailinux.me/wp-json/triforce/v1/" + action, json=payload
            )
            if response.status_code == 403:
                raise HTTPException(403, "WordPress-Zugriff verweigert")
            response.raise_for_status()
            result = response.json()
            if isinstance(result, dict):
                uid = result.get("uid")
                # Redis-backed WordPress transients return scalar ints as
                # strings across processes; normalize only canonical IDs.
                if isinstance(uid, str) and re.fullmatch(r"[1-9][0-9]*", uid):
                    uid = int(uid)
                if type(uid) is int and uid > 0:
                    result["uid"] = uid
                    return result
    except (httpx.HTTPError, ValueError):
        pass
    raise HTTPException(503, "WordPress nicht verfügbar")


async def check_admin(identity):
    if identity["provider"] == "wordpress":
        result = await wordpress("check", {"ticket": identity["ticket"]})
        if result["uid"] != identity["uid"]:
            raise HTTPException(403, "WordPress-Zugriff verweigert")
    elif identity != {"provider": "google", "email": OWNER}:
        raise HTTPException(403, "Keine Berechtigung")


OWNER = "admin@ailinux.me"
ISSUER = "https://api.ailinux.me/triforce-oauth"
PATH = "/v1/mcp/triforce"
RESOURCE = "https://api.ailinux.me" + PATH
DIRECTORY = Path.home() / ".local/state/triforce-dev-oauth"
logger = logging.getLogger("ailinux.oauth")
ACCESS_TTL = 900
REFRESH_TTL = 90 * 86400


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def log_rejected_resource(endpoint, client_id):
    """Count clients rejected for omitting the RFC 8707 resource parameter.

    Step B of the resource-indicator rollout: missing resource is rejected.
    Only the event, endpoint and client_id are logged (never tokens, codes,
    secrets, parameter values or query strings); the client_id is sanitized
    because the authorize path logs it before client validation.
    """
    safe = re.sub(r"[^A-Za-z0-9._~:/?#@!$&'()*+,;=%-]", "-", str(client_id or "-"))
    logger.warning(
        "oauth_resource_rejected endpoint=%s client_id=%s",
        endpoint,
        safe[:200] or "-",
    )


def pkce(verifier):
    return (
        base64.urlsafe_b64encode(bytes.fromhex(digest(verifier))).decode().rstrip("=")
    )


@contextmanager
def transaction():
    DIRECTORY.mkdir(parents=True, mode=0o700, exist_ok=True)
    if DIRECTORY.stat().st_mode & 0o077:
        raise RuntimeError("OAuth state directory must be private")
    db = sqlite3.connect(DIRECTORY / "owner.sqlite3", isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS grants (
            key TEXT PRIMARY KEY, kind TEXT, family TEXT, expires INTEGER, data TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS expiry ON grants(expires)")
        db.execute("DELETE FROM grants WHERE expires <= ?", (int(time.time()),))
        yield db
        db.commit()
    finally:
        db.close()


def save(db, kind, data, ttl, family=""):
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO grants VALUES (?,?,?,?,?)",
        (digest(token), kind, family, int(time.time()) + ttl, json.dumps(data)),
    )
    return token


def consume(token, kind):
    with transaction() as db:
        row = db.execute(
            "DELETE FROM grants WHERE key=? AND kind=? RETURNING data",
            (digest(token), kind),
        ).fetchone()
    if not row:
        raise HTTPException(403, "Anmeldung abgelaufen. Bitte erneut verbinden.")
    return json.loads(row[0])


def revoke(token):
    with transaction() as db:
        db.execute(
            "DELETE FROM grants WHERE family IN (SELECT family FROM grants WHERE key=? AND family!='')",
            (digest(token),),
        )


async def exchange(form):
    token = form.get(
        "code" if form.get("grant_type") == "authorization_code" else "refresh_token",
        "",
    )
    with transaction() as db:
        row = db.execute(
            "SELECT data FROM grants WHERE key=? AND kind IN ('code','refresh')",
            (digest(token),),
        ).fetchone()
    if row:
        await check_admin(json.loads(row[0])["identity"])
    return await run_in_threadpool(_exchange, form)


def _exchange(form):
    grant = form.get("grant_type")
    if grant not in ("authorization_code", "refresh_token"):
        return None
    kind = "code" if grant == "authorization_code" else "refresh"
    key = digest(form.get("code" if kind == "code" else "refresh_token", ""))
    with transaction() as db:
        row = db.execute(
            "SELECT kind, family, data FROM grants WHERE key=?", (key,)
        ).fetchone()
        if not row:
            return None
        actual, family, raw = row
        data = json.loads(raw)
        if "resource" not in form:
            # Mandatory since step B. Reject before consuming the code or
            # marking the refresh token spent, so a client that retries
            # with the resource parameter can still complete the grant.
            log_rejected_resource("token", data["client_id"])
            return None
        if (
            data["client_id"] != form.get("client_id")
            or form.get("resource") != RESOURCE
            # Grants issued before audience binding carry no aud; they are
            # treated as Dev-audience once instead of being invalidated.
            or data.get("aud", RESOURCE) != RESOURCE
        ):
            return None
        if actual == "spent" and kind == "refresh":
            db.execute("DELETE FROM grants WHERE family=?", (family,))
            return None
        if actual != kind:
            return None
        if kind == "code":
            verifier = form.get("code_verifier", "")
            if (
                data["redirect_uri"] != form.get("redirect_uri")
                or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                or not secrets.compare_digest(pkce(verifier), data["challenge"])
            ):
                return None
            family = secrets.token_urlsafe(24)
            db.execute("DELETE FROM grants WHERE key=?", (key,))
        else:
            db.execute("UPDATE grants SET kind='spent' WHERE key=?", (key,))
        identity = {
            "client_id": data["client_id"],
            "identity": data["identity"],
            "aud": RESOURCE,
        }
        return {
            "token_type": "Bearer",
            "scope": "mcp",
            "expires_in": ACCESS_TTL,
            "access_token": save(db, "access", identity, ACCESS_TTL, family),
            "refresh_token": save(db, "refresh", identity, REFRESH_TTL, family),
        }


async def authenticate(request):
    headers = request.headers.getlist("authorization")
    match = (
        re.fullmatch(r"Bearer ([a-zA-Z0-9_-]{43})", headers[0], re.I)
        if len(headers) == 1
        else None
    )
    if match:
        with transaction() as db:
            row = db.execute(
                "SELECT data FROM grants WHERE key=? AND kind='access'",
                (digest(match[1]),),
            ).fetchone()
        if row:
            grant = json.loads(row[0])
            # Audience binding (RFC 8707): a token issued for another
            # resource is rejected here. Legacy grants without aud are
            # treated as Dev-audience so existing sessions survive.
            if grant.get("aud", RESOURCE) != RESOURCE:
                raise HTTPException(
                    401,
                    "TriForce OAuth required",
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource{PATH}", scope="mcp"'
                    },
                )
            identity = grant["identity"]
            await check_admin(identity)
            request.state.mcp_auth_user = identity["email"]
            request.state.mcp_auth_method = "dev_oauth"
            request.state.mcp_auth_client_id = grant["client_id"]
            request.state.mcp_auth_full_access = True
            return identity["email"]
    raise HTTPException(
        401,
        "TriForce OAuth required",
        headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource{PATH}", scope="mcp"'
        },
    )
