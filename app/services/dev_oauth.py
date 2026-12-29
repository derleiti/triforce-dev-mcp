"""Single-issuer OAuth with explicit, coordinated backend selection."""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from . import dev_oauth_maria as maria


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


_admin_cache = {}


def _cached_role(key):
    cached = _admin_cache.get(key)
    if isinstance(cached, tuple) and len(cached) == 2:
        expires, role = cached
        if expires > time.time() and role in ("owner", "contributor", "superadmin", "admin"):
            from .dev_contributor import normalize_role
            return normalize_role(role)
        return None
    if isinstance(cached, (int, float)) and cached > time.time():
        return "superadmin"
    return None


def wordpress_role(result, fallback="superadmin"):
    """Old plugins omit role; a successful check then still means superadmin."""
    from .dev_contributor import normalize_role

    role = result.get("role") if isinstance(result, dict) else None
    normalized = normalize_role(role)
    if normalized:
        return normalized
    if role in (None, ""):
        return normalize_role(fallback) or "superadmin"
    raise HTTPException(403, "WordPress-Zugriff verweigert")


async def check_access(identity):
    """Return the live Dev role after the short positive cache window."""
    if identity.get("provider") == "google":
        if identity.get("email") == OWNER and set(identity) <= {"provider", "email", "role"}:
            return "superadmin"
        raise HTTPException(403, "Keine Berechtigung")
    if identity.get("provider") == "wordpress":
        # Positive-only 30s cache (Entry 341 / Mistral C): errors and 403
        # are never cached, so revocation propagates within ADMIN_CACHE_TTL.
        key = digest(identity["ticket"] + ":" + str(identity["uid"]))
        cached = _cached_role(key)
        if cached:
            return cached
        try:
            result = await wordpress("check", {"ticket": identity["ticket"]})
            if result["uid"] != identity["uid"]:
                raise HTTPException(403, "WordPress-Zugriff verweigert")
            role = wordpress_role(result)
        except HTTPException:
            _admin_cache.pop(key, None)
            raise
        _admin_cache[key] = (time.time() + ADMIN_CACHE_TTL, role)
        return role
    raise HTTPException(403, "Keine Berechtigung")


async def check_admin(identity):
    if await check_access(identity) != "superadmin":
        raise HTTPException(403, "WordPress-Zugriff verweigert")


OWNER = "admin@ailinux.me"
ISSUER = "https://api.ailinux.me/triforce-oauth"
PATH = "/v1/mcp/triforce"
RESOURCE = "https://api.ailinux.me" + PATH
DIRECTORY = Path.home() / ".local/state/triforce-dev-oauth"
logger = logging.getLogger("ailinux.oauth")
ACCESS_TTL = 900
REFRESH_TTL = 90 * 86400
REFRESH_GRACE = 90  # seconds, Entry 341 (Mistral A: 60-120)
ADMIN_CACHE_TTL = 30  # seconds, positive-only (Mistral C)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def log_missing_resource(endpoint, client_id):
    """Count clients that omit the RFC 8707 resource parameter.

    Step A of the resource-indicator rollout: missing resource is still
    accepted, only logged (event, endpoint, client_id; never tokens,
    codes, secrets or query strings) so step B (mandatory resource) can
    be decided on real client data.
    """
    logger.info(
        "oauth_resource_missing endpoint=%s client_id=%s",
        endpoint,
        client_id or "-",
    )


def log_token_outcome(grant, result, reason, client_id):
    """Reason-code outcome log (Mistral B): never token values/hashes/codes."""
    hashed = digest(client_id)[:12] if client_id else "-"
    alert = result != "ok" or reason in ("spent_reuse_grace", "spent_reuse_revoked")
    log = logger.warning if alert else logger.info
    log(
        "oauth_token grant=%s result=%s reason=%s client_id_hash=%s",
        grant or "-",
        result,
        reason,
        hashed,
    )


def pkce(verifier):
    return (
        base64.urlsafe_b64encode(bytes.fromhex(digest(verifier))).decode().rstrip("=")
    )


def using_maria():
    return os.environ.get("TF_OAUTH_BACKEND", "sqlite") == "mariadb"


def encode(data):
    raw = json.dumps(data)
    return maria.cipher().encrypt(raw.encode()) if using_maria() else raw


def decode(raw):
    return json.loads(maria.decrypt(raw) if using_maria() else raw)


@contextmanager
def transaction():
    if using_maria():
        with maria.transaction() as db:
            yield db
        return
    if os.environ.get("TF_OAUTH_BACKEND", "sqlite") != "sqlite":
        raise RuntimeError("Unknown OAuth backend")
    DIRECTORY.mkdir(parents=True, mode=0o700, exist_ok=True)
    if DIRECTORY.stat().st_mode & 0o077:
        raise RuntimeError("OAuth state directory must be private")
    db = sqlite3.connect(DIRECTORY / "owner.sqlite3", isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS grants (
            `key` TEXT PRIMARY KEY, kind TEXT, family TEXT, expires INTEGER, data TEXT)""")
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
        (digest(token), kind, family, int(time.time()) + ttl, encode(data)),
    )
    return token


def issue(kind, data, ttl):
    with transaction() as db:
        return save(db, kind, data, ttl)


def read_grant(token, kinds):
    placeholders = ",".join("?" for _ in kinds)
    with transaction() as db:
        return db.execute(
            f"SELECT data FROM grants WHERE `key`=? AND expires>? AND kind IN ({placeholders})",
            (digest(token), int(time.time()), *kinds),
        ).fetchone()


def consume(token, kind):
    with transaction() as db:
        row = db.execute(
            "DELETE FROM grants WHERE `key`=? AND kind=? AND expires>? RETURNING data",
            (digest(token), kind, int(time.time())),
        ).fetchone()
        if not row:
            raise HTTPException(403, "Anmeldung abgelaufen. Bitte erneut verbinden.")
        return decode(row[0])


def revoke(token):
    with transaction() as db:
        db.execute(
            "DELETE FROM grants WHERE family IN (SELECT family FROM grants WHERE `key`=? AND family!='')",
            (digest(token),),
        )


async def exchange(form):
    token = form.get(
        "code" if form.get("grant_type") == "authorization_code" else "refresh_token",
        "",
    )
    row = await run_in_threadpool(read_grant, token, ("code", "refresh", "spent"))
    if row:
        data = decode(row[0])
        try:
            await check_access(data["identity"])
        except HTTPException as exc:
            logger.warning("oauth_identity_check_failed status=%d", exc.status_code)
            # Entry 341: a valid grant whose WP proof is stale used to
            # 403 here before any outcome log, hiding which client is
            # retrying. Log reason-code only (client_id hashed, never
            # token values/hashes/codes), keep 403, token unconsumed.
            log_token_outcome(
                form.get("grant_type"),
                "error",
                "wp_check_failed",
                data.get("client_id") or form.get("client_id"),
            )
            raise
    return await run_in_threadpool(_exchange, form)


def _exchange(form):
    grant = form.get("grant_type")
    if grant not in ("authorization_code", "refresh_token"):
        log_token_outcome(grant, "rejected", "unsupported_grant", form.get("client_id"))
        return None
    kind = "code" if grant == "authorization_code" else "refresh"
    key = digest(form.get("code" if kind == "code" else "refresh_token", ""))
    with transaction() as db:
        row = db.execute(
            "SELECT kind, family, data FROM grants WHERE `key`=? AND expires>?"
            + (" FOR UPDATE" if using_maria() else ""), (key, int(time.time()))
        ).fetchone()
        if not row:
            log_token_outcome(grant, "rejected", "unknown_token", form.get("client_id"))
            return None
        actual, family, raw = row
        data = decode(raw)

        def reject(reason, revoke_family=False):
            if revoke_family and family:
                db.execute("DELETE FROM grants WHERE family=?", (family,))
            log_token_outcome(grant, "rejected", reason, form.get("client_id"))

        # Foreign client/resource on a refresh token: immediate family
        # revocation + alarm log (Mistral A). Codes have no family yet.
        if data["client_id"] != form.get("client_id"):
            return reject("client_mismatch", revoke_family=kind == "refresh")
        # Missing resource is accepted and logged (step A, same as
        # authorize/code exchange; see log_missing_resource below).
        # Clients that omit it on refresh (e.g. Muse connector)
        # must not lose their grant; a wrong value still rejects
        # with family revocation, and the grant audience is bound.
        if form.get("resource", RESOURCE) != RESOURCE:
            return reject("resource_mismatch", revoke_family=kind == "refresh")
        if data.get("aud", RESOURCE) != RESOURCE:
            return reject("audience_mismatch")
        grace = False
        if actual == "spent" and kind == "refresh":
            spent_at = data.get("spent_at", 0)
            if time.time() - spent_at <= REFRESH_GRACE:
                # Benign parallel-refresh race: same client/family only
                # (checked above), logged + alerted, never silent.
                grace = True
                log_token_outcome(grant, "ok", "spent_reuse_grace", data["client_id"])
            else:
                return reject("spent_reuse_revoked", revoke_family=True)
        elif actual != kind:
            return reject("kind_mismatch")
        if kind == "code":
            verifier = form.get("code_verifier", "")
            if (
                data["redirect_uri"] != form.get("redirect_uri")
                or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                or not secrets.compare_digest(pkce(verifier), data["challenge"])
            ):
                return reject("pkce_mismatch")
            family = secrets.token_urlsafe(24)
            db.execute("DELETE FROM grants WHERE `key`=?", (key,))
        elif not grace:
            data["spent_at"] = int(time.time())
            db.execute(
                "UPDATE grants SET kind='spent', data=? WHERE `key`=?",
                (encode(data), key),
            )
        if "resource" not in form:
            log_missing_resource("token", data["client_id"])
        stored_role = data.get("role") or (data.get("identity") or {}).get("role")
        identity = {
            "client_id": data["client_id"],
            "identity": data["identity"],
            "aud": RESOURCE,
        }
        if stored_role:
            identity["role"] = stored_role
        result = {
            "token_type": "Bearer",
            "scope": "mcp",
            "expires_in": ACCESS_TTL,
            "access_token": save(db, "access", identity, ACCESS_TTL, family),
            "refresh_token": save(db, "refresh", identity, REFRESH_TTL, family),
        }
        if not grace:
            log_token_outcome(
                grant,
                "ok",
                "code_exchanged" if kind == "code" else "rotated",
                data["client_id"],
            )
        return result


async def authenticate(request):
    headers = request.headers.getlist("authorization")
    match = (
        re.fullmatch(r"Bearer ([a-zA-Z0-9_-]{43})", headers[0], re.IGNORECASE)
        if len(headers) == 1
        else None
    )
    if match:
        row = await run_in_threadpool(read_grant, match[1], ("access",))
        if row:
            grant = decode(row[0])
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
            live_role = await check_access(identity)
            from .dev_contributor import resolve_grant_role

            stored_role = grant.get("role") or identity.get("role")
            role = resolve_grant_role(stored_role, live_role)
            if role not in ("superadmin", "admin"):
                raise HTTPException(403, "WordPress-Zugriff verweigert")
            request.state.mcp_auth_user = identity["email"]
            request.state.mcp_auth_method = "dev_oauth"
            request.state.mcp_auth_client_id = grant["client_id"]
            request.state.mcp_auth_role = role
            request.state.mcp_auth_full_access = role == "superadmin"
            return identity["email"]
    raise HTTPException(
        401,
        "TriForce OAuth required",
        headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource{PATH}", scope="mcp"'
        },
    )
