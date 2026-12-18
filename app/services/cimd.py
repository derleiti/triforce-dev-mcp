"""Client ID Metadata Documents (CIMD) for the Dev MCP authorization server.

A CIMD client presents its client_id as an HTTPS URL; the document served
there names the client's redirect URIs. Fetching an attacker-chosen URL from
the authorization server is an SSRF surface, so resolution is deliberately
narrow:

- HTTPS only, port 443 only, no userinfo/query/fragment, path required.
- Every DNS answer (A and AAAA) must be a globally routable address;
  private, loopback, link-local, CGNAT, multicast, reserved and
  IPv4-mapped forms are rejected, as are our own and internal hostnames.
- The TCP connection goes to a validated IP address (pinned), while TLS
  SNI and certificate verification still use the hostname, so DNS
  rebinding between the check and the connect cannot redirect the fetch
  to an internal address.
- Redirects are not followed, the body is size-capped, only JSON content
  types are accepted, and the whole fetch has a short deadline.
- Results are cached (positive and negative) and fetch attempts are rate
  limited per source IP and per target host against amplification.

The document never grants anything by itself: owner admin proof, explicit
consent and PKCE S256 stay mandatory in the authorize flow, and only the
public-client profile (token_endpoint_auth_method "none", no secret) is
accepted.
"""

import http.client
import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

logger = logging.getLogger("ailinux.oauth")

MAX_BYTES = 64 * 1024
TIMEOUT = 3.0
CACHE_TTL = 300
NEGATIVE_TTL = 60
MAX_CACHE_ENTRIES = 256
RATE_WINDOW = 60
RATE_PER_IP = 10
RATE_PER_HOST = 20
MAX_REDIRECT_URIS = 10
MAX_CLIENT_NAME = 100

_OWN_HOSTS = {"api.ailinux.me", "ailinux.me", "localhost", "metadata.google.internal"}
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".home", ".corp", ".intranet")

_cache = {}
_attempts = {}
_lock = threading.Lock()


class CimdError(Exception):
    """Rejection with a log-safe category; never carries document content."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def is_cimd_client_id(value):
    return isinstance(value, str) and value.startswith("https://")


def _parse(url):
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 2048
        or any(c.isspace() or ord(c) < 32 for c in url)
    ):
        raise CimdError("invalid_url")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise CimdError("invalid_url") from None
    if (
        parts.scheme != "https"
        or not host
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or port not in (None, 443)
        or parts.path in ("", "/")
    ):
        raise CimdError("invalid_url")
    host = host.lower()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise CimdError("invalid_url") from None
    if host.endswith(".") or host in _OWN_HOSTS or "." not in host:
        raise CimdError("blocked_host")
    if host.endswith(_INTERNAL_SUFFIXES):
        raise CimdError("blocked_host")
    return parts, host


def _is_public(ip):
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolve(host):
    """All DNS answers must be public; one private answer poisons the host."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise CimdError("dns_failed") from None
    addresses = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            raise CimdError("dns_failed") from None
        if not _is_public(ip):
            raise CimdError("blocked_address")
        if ip not in addresses:
            addresses.append(ip)
    if not addresses:
        raise CimdError("dns_failed")
    return addresses


def _fetch_pinned(parts, host, ip):
    """GET the document from a validated IP; TLS still verifies the hostname."""
    deadline = time.monotonic() + TIMEOUT
    raw = socket.create_connection((str(ip), 443), timeout=TIMEOUT)
    try:
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls = context.wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    connection = http.client.HTTPConnection(str(ip), 443, timeout=TIMEOUT)
    connection.sock = tls
    try:
        connection.putrequest("GET", parts.path, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", host)
        connection.putheader("Accept", "application/json")
        connection.putheader("User-Agent", "TriForce-CIMD/1.0")
        connection.putheader("Connection", "close")
        connection.endheaders()
        response = connection.getresponse()
        if response.status != 200:
            # Includes 3xx: redirects are never followed, so a redirect to
            # an internal address cannot bypass the address check.
            raise CimdError("http_status")
        content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json" and not content_type.endswith("+json"):
            raise CimdError("bad_content_type")
        length = response.getheader("Content-Length")
        if length is not None:
            try:
                if int(length) > MAX_BYTES:
                    raise CimdError("oversized")
            except ValueError:
                raise CimdError("bad_response") from None
        body = b""
        while len(body) <= MAX_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CimdError("timeout")
            tls.settimeout(remaining)
            chunk = response.read(min(8192, MAX_BYTES + 1 - len(body)))
            if not chunk:
                break
            body += chunk
        if len(body) > MAX_BYTES:
            raise CimdError("oversized")
        return body
    finally:
        connection.close()


def _validate(document, url):
    if not isinstance(document, dict):
        raise CimdError("invalid_document")
    if document.get("client_id") != url:
        raise CimdError("client_id_mismatch")
    if document.get("client_secret"):
        raise CimdError("secret_not_allowed")
    if document.get("token_endpoint_auth_method", "none") != "none":
        raise CimdError("bad_auth_method")
    redirect_uris = document.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not 1 <= len(redirect_uris) <= MAX_REDIRECT_URIS
        or any(not isinstance(uri, str) or not uri or len(uri) > 2048 for uri in redirect_uris)
    ):
        raise CimdError("invalid_document")
    grant_types = document.get("grant_types")
    if grant_types is not None and (
        not isinstance(grant_types, list)
        or "authorization_code" not in grant_types
        or not set(grant_types) <= {"authorization_code", "refresh_token"}
    ):
        raise CimdError("invalid_document")
    response_types = document.get("response_types")
    if response_types is not None and (
        not isinstance(response_types, list) or not set(response_types) <= {"code"} or not response_types
    ):
        raise CimdError("invalid_document")
    name = document.get("client_name")
    if name is not None and not isinstance(name, str):
        raise CimdError("invalid_document")
    if name:
        # Foreign-controlled display text: strip controls, cap length. The
        # consent page additionally HTML-escapes it; logo_uri is never
        # rendered or fetched.
        name = "".join(c for c in name if ord(c) >= 32)[:MAX_CLIENT_NAME].strip() or None
    return {
        "client_id": url,
        "redirect_uris": list(redirect_uris),
        "client_name": name,
    }


def _rate_check(key, limit, now):
    if len(_attempts) > 1024:
        for stale in [k for k, v in _attempts.items() if not v or now - v[-1] >= RATE_WINDOW]:
            del _attempts[stale]
    attempts = [t for t in _attempts.get(key, []) if now - t < RATE_WINDOW]
    if len(attempts) >= limit:
        _attempts[key] = attempts
        raise CimdError("rate_limited")
    attempts.append(now)
    _attempts[key] = attempts


def _store(url, value, ttl, now):
    if len(_cache) >= MAX_CACHE_ENTRIES:
        expired = [key for key, (expiry, _) in _cache.items() if expiry <= now]
        for key in expired:
            del _cache[key]
        while len(_cache) >= MAX_CACHE_ENTRIES:
            _cache.pop(next(iter(_cache)))
    _cache[url] = (now + ttl, value)


def resolve_client(client_id, source_ip=None):
    """Return the validated CIMD client or raise CimdError. Blocking; call
    from a threadpool. Cache and rate-limit state are per process."""
    parts, host = _parse(client_id)
    now = time.monotonic()
    with _lock:
        cached = _cache.get(client_id)
        if cached and cached[0] > now:
            if isinstance(cached[1], str):
                raise CimdError(cached[1])
            return dict(cached[1])
    try:
        with _lock:
            if source_ip:
                _rate_check("ip:" + str(source_ip), RATE_PER_IP, now)
            _rate_check("host:" + host, RATE_PER_HOST, now)
        body = None
        last_error = None
        for ip in _resolve(host):
            try:
                body = _fetch_pinned(parts, host, ip)
                break
            except CimdError:
                raise
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                last_error = error
        if body is None:
            raise CimdError("fetch_failed") from last_error
        try:
            document = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise CimdError("invalid_json") from None
        client = _validate(document, client_id)
    except CimdError as error:
        logger.warning("cimd_rejected reason=%s host=%s", error.reason, host)
        if error.reason != "rate_limited":
            with _lock:
                _store(client_id, error.reason, NEGATIVE_TTL, time.monotonic())
        raise
    with _lock:
        _store(client_id, client, CACHE_TTL, time.monotonic())
    return dict(client)


def _reset_state():
    with _lock:
        _cache.clear()
        _attempts.clear()
