"""CIMD client resolution (SSRF guards) and authorize/consent integration.

DNS and document fetch are mocked; no test touches the network.
"""

import ipaddress
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import oauth_service as routes
from app.services import cimd, dev_oauth as auth

CLIENT_ID = "https://client.example.com/.well-known/oauth-client.json"
URI = "https://client.example.com/callback"
VERIFIER = "x" * 64
ORIGIN = {"origin": "https://api.ailinux.me"}


@pytest.fixture(autouse=True)
def clean_cimd_state():
    cimd._reset_state()
    yield
    cimd._reset_state()


def document(**overrides):
    doc = {
        "client_id": CLIENT_ID,
        "client_name": "Example Client",
        "redirect_uris": [URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def fetch(monkeypatch):
    """Mock DNS to one public address and the pinned fetch to a document."""
    calls = []
    state = {"body": json.dumps(document()).encode()}

    monkeypatch.setattr(
        cimd, "_resolve", lambda host: [ipaddress.ip_address("93.184.216.34")]
    )

    def fake_fetch(parts, host, ip):
        calls.append((host, str(ip)))
        body = state["body"]
        if isinstance(body, Exception):
            raise body
        if callable(body):
            return body(parts, host)
        return body

    monkeypatch.setattr(cimd, "_fetch_pinned", fake_fetch)
    return state, calls



def test_fetch_requires_tls12(monkeypatch):
    """CodeQL py/insecure-protocol: never negotiate below TLS 1.2."""
    import ssl as ssl_module
    from types import SimpleNamespace
    from urllib.parse import urlsplit as split

    seen = {}

    class FakeContext:
        minimum_version = None

        def wrap_socket(self, raw, server_hostname=None):
            seen["minimum_version"] = self.minimum_version
            seen["server_hostname"] = server_hostname
            return raw

    class FakeConnection:
        def __init__(self, *a, **k):
            self.sock = None

        def putrequest(self, *a, **k):
            pass

        def putheader(self, *a, **k):
            pass

        def endheaders(self):
            pass

        def getresponse(self):
            return SimpleNamespace(status=500, getheader=lambda name: None)

        def close(self):
            pass

    monkeypatch.setattr(cimd.ssl, "create_default_context", FakeContext)
    monkeypatch.setattr(
        cimd.socket, "create_connection", lambda addr, timeout=None: object()
    )
    monkeypatch.setattr(cimd.http.client, "HTTPConnection", FakeConnection)
    with pytest.raises(cimd.CimdError):
        cimd._fetch_pinned(
            split(CLIENT_ID), "client.example.com", ipaddress.ip_address("93.184.216.34")
        )
    assert seen["minimum_version"] == ssl_module.TLSVersion.TLSv1_2
    assert seen["server_hostname"] == "client.example.com"


def test_valid_document_resolves(fetch):
    client = cimd.resolve_client(CLIENT_ID, "203.0.113.9")
    assert client["client_id"] == CLIENT_ID
    assert client["redirect_uris"] == [URI]
    assert client["client_name"] == "Example Client"


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"client_id": "https://other.example.com/client.json"}, "client_id_mismatch"),
        ({"client_secret": "shh"}, "secret_not_allowed"),
        ({"token_endpoint_auth_method": "client_secret_basic"}, "bad_auth_method"),
        ({"redirect_uris": []}, "invalid_document"),
        ({"redirect_uris": "https://client.example.com/callback"}, "invalid_document"),
        ({"grant_types": ["client_credentials"]}, "invalid_document"),
        ({"response_types": ["token"]}, "invalid_document"),
        ({"client_name": 42}, "invalid_document"),
    ],
)
def test_invalid_documents_rejected(fetch, overrides, reason):
    fetch[0]["body"] = json.dumps(document(**overrides)).encode()
    with pytest.raises(cimd.CimdError) as error:
        cimd.resolve_client(CLIENT_ID)
    assert error.value.reason == reason


def test_invalid_json_rejected(fetch):
    fetch[0]["body"] = b"<html>not json</html>"
    with pytest.raises(cimd.CimdError) as error:
        cimd.resolve_client(CLIENT_ID)
    assert error.value.reason == "invalid_json"


@pytest.mark.parametrize(
    "url,reason",
    [
        ("http://client.example.com/client.json", "invalid_url"),
        ("https://client.example.com", "invalid_url"),
        ("https://client.example.com/", "invalid_url"),
        ("https://user:pass@client.example.com/client.json", "invalid_url"),
        ("https://client.example.com/client.json#frag", "invalid_url"),
        ("https://client.example.com/client.json?x=1", "invalid_url"),
        ("https://client.example.com:8443/client.json", "invalid_url"),
        ("https://api.ailinux.me/client.json", "blocked_host"),
        ("https://ailinux.me/client.json", "blocked_host"),
        ("https://localhost/client.json", "blocked_host"),
        ("https://metadata.google.internal/client.json", "blocked_host"),
        ("https://nas.local/client.json", "blocked_host"),
        ("https://127.0.0.1/client.json", "blocked_address"),
        ("https://10.0.0.5/client.json", "blocked_address"),
        ("https://[::1]/client.json", "blocked_host"),
    ],
)
def test_dangerous_client_ids_rejected(url, reason):
    with pytest.raises(cimd.CimdError) as error:
        cimd.resolve_client(url)
    assert error.value.reason == reason


@pytest.mark.parametrize(
    "answers",
    [
        ["192.168.1.10"],
        ["93.184.216.34", "10.10.0.2"],  # one private answer poisons the host
        ["::ffff:127.0.0.1"],  # IPv4-mapped loopback
        ["169.254.169.254"],  # cloud metadata
        ["100.64.0.1"],  # CGNAT
    ],
)
def test_dns_to_non_public_address_rejected(monkeypatch, answers):
    def fake_getaddrinfo(host, port, proto=0):
        return [
            (
                10 if ":" in answer else 2,
                1,
                proto,
                "",
                (answer, port),
            )
            for answer in answers
        ]

    monkeypatch.setattr(cimd.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(cimd.CimdError) as error:
        cimd.resolve_client(CLIENT_ID)
    assert error.value.reason == "blocked_address"


@pytest.mark.parametrize(
    "reason", ["http_status", "oversized", "bad_content_type", "timeout"]
)
def test_fetch_failures_rejected_and_negative_cached(fetch, reason):
    fetch[0]["body"] = cimd.CimdError(reason)
    for _ in range(2):
        with pytest.raises(cimd.CimdError) as error:
            cimd.resolve_client(CLIENT_ID)
        assert error.value.reason == reason
    assert len(fetch[1]) == 1  # second answer came from the negative cache


def test_positive_cache_avoids_refetch(fetch):
    cimd.resolve_client(CLIENT_ID)
    cimd.resolve_client(CLIENT_ID)
    assert len(fetch[1]) == 1


def test_rate_limit_per_source_ip(fetch, monkeypatch):
    monkeypatch.setattr(cimd, "RATE_PER_IP", 2)

    def body_for(parts, host):
        return json.dumps(
            document(client_id=f"https://{host}{parts.path}")
        ).encode()

    fetch[0]["body"] = body_for
    cimd.resolve_client("https://one.example.com/client.json", "203.0.113.9")
    cimd.resolve_client("https://two.example.com/client.json", "203.0.113.9")
    with pytest.raises(cimd.CimdError) as error:
        cimd.resolve_client("https://three.example.com/client.json", "203.0.113.9")
    assert error.value.reason == "rate_limited"


@pytest.fixture
def client(tmp_path, monkeypatch, fetch):
    monkeypatch.setattr(auth, "DIRECTORY", tmp_path / "oauth")
    monkeypatch.setattr(routes, "ACCOUNTS", tmp_path / "users.json")
    monkeypatch.delenv("MCP_OAUTH_REDIRECT_URIS", raising=False)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app, base_url="https://api.ailinux.me", follow_redirects=False)


def authorize_params(**overrides):
    params = dict(
        response_type="code",
        client_id=CLIENT_ID,
        state="opaque-state",
        redirect_uri=URI,
        code_challenge_method="S256",
        code_challenge=auth.pkce(VERIFIER),
        resource=auth.RESOURCE,
        scope="mcp",
    )
    params.update(overrides)
    return params


def test_metadata_advertises_cimd_and_register_issued_at(client):
    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["client_id_metadata_document_supported"] is True
    registered = client.post(
        "/register", json={"redirect_uris": ["https://chatgpt.com/callback"]}
    )
    assert registered.status_code == 201
    assert abs(registered.json()["client_id_issued_at"] - int(time.time())) < 60


def test_authorize_cimd_missing_resource_rejected_without_fetch(client, fetch):
    params = authorize_params()
    del params["resource"]
    response = client.get("/authorize", params=params)
    assert response.status_code == 400
    assert fetch[1] == []


def test_authorize_with_cimd_client(client):
    response = client.get("/authorize", params=authorize_params())
    assert response.status_code == 200
    assert CLIENT_ID in response.text


def test_authorize_cimd_unlisted_redirect_rejected(client):
    response = client.get(
        "/authorize",
        params=authorize_params(redirect_uri="https://client.example.com/other"),
    )
    assert response.status_code == 400


def test_authorize_cimd_document_mismatch_rejected(client, fetch):
    fetch[0]["body"] = json.dumps(
        document(client_id="https://evil.example.com/client.json")
    ).encode()
    response = client.get("/authorize", params=authorize_params())
    assert response.status_code == 400


def test_dcr_authorize_unchanged(client):
    cid = client.post(
        "/register", json={"redirect_uris": ["https://chatgpt.com/callback"]}
    ).json()["client_id"]
    response = client.get(
        "/authorize",
        params=authorize_params(
            client_id=cid, redirect_uri="https://chatgpt.com/callback"
        ),
    )
    assert response.status_code == 200


def test_full_cimd_flow_consent_escapes_name(client, fetch, monkeypatch):
    fetch[0]["body"] = json.dumps(
        document(client_name="<script>alert(1)</script> Evil")
    ).encode()

    async def fake_wordpress(action, payload):
        if action == "exchange":
            return {
                "state": fake_wordpress.nonce,
                "uid": 1,
                "email": auth.OWNER,
                "ticket": "ticket",
            }
        return {"uid": 1}

    monkeypatch.setattr(auth, "wordpress", fake_wordpress)
    response = client.get("/authorize", params=authorize_params())
    assert response.status_code == 200
    fake_wordpress.nonce = re.search(
        r'admin-post\.php\?action=triforce_owner&(?:amp;)?state=([^"]+)',
        response.text,
    )[1]
    consent = client.post(
        "/authorize/wordpress", headers={"origin": "https://ailinux.me"}, data={"proof": "proof"}
    )
    assert consent.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in consent.text
    assert "<script>alert(1)</script>" not in consent.text
    assert CLIENT_ID in consent.text
    csrf = re.search('name="csrf" value="([^"]+)"', consent.text)[1]
    reply = client.post(
        "/consent", headers=ORIGIN, data={"csrf": csrf, "choice": "allow"}
    )
    assert reply.status_code == 303
    result = parse_qs(urlsplit(reply.headers["location"]).query)
    token = client.post(
        "/token",
        data=dict(
            grant_type="authorization_code",
            code=result["code"][0],
            client_id=CLIENT_ID,
            redirect_uri=URI,
            code_verifier=VERIFIER,
            resource=auth.RESOURCE,
        ),
    )
    assert token.status_code == 200
    refresh = client.post(
        "/token",
        data=dict(
            grant_type="refresh_token",
            refresh_token=token.json()["refresh_token"],
            client_id=CLIENT_ID,
            resource=auth.RESOURCE,
        ),
    )
    assert refresh.status_code == 200


def test_idna_host_normalized_for_dns_and_sni():
    _, host = cimd._parse("https://münchen.example.com/client.json")
    assert host == "xn--mnchen-3ya.example.com"
