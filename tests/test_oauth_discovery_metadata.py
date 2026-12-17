"""OAuth discovery must advertise one issuer on every variant.

The consent redirect always sends iss=auth.ISSUER (RFC 9207). Metadata
variants that advertised the bare origin as issuer made strict clients
reject the authorization response, and the root protected-resource
document named the Dev resource for unrelated resources on the host
(RFC 9728 section 3.3).
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import mcp, oauth_service as routes
from app.services import dev_oauth as auth


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(mcp.public_router, prefix="/v1")
    app.include_router(routes.router)
    return TestClient(app, base_url="https://api.ailinux.me")


def test_authorization_server_metadata_identical_on_all_variants(client):
    variants = [
        client.get("/.well-known/oauth-authorization-server"),
        client.get("/.well-known/oauth-authorization-server/triforce-oauth"),
        client.get("/v1/.well-known/oauth-authorization-server"),
    ]
    assert [r.status_code for r in variants] == [200, 200, 200]
    bodies = [r.json() for r in variants]
    assert bodies[0] == bodies[1] == bodies[2]


def test_metadata_issuer_matches_consent_iss(client):
    meta = client.get("/.well-known/oauth-authorization-server").json()
    # oauth_service consent redirect sends iss=auth.ISSUER; discovery must
    # advertise exactly that issuer or RFC 9207 mix-up checks fail.
    assert meta["issuer"] == auth.ISSUER == "https://api.ailinux.me/triforce-oauth"
    assert meta["authorization_response_iss_parameter_supported"] is True
    for key in ("authorization_endpoint", "token_endpoint",
                "registration_endpoint", "revocation_endpoint"):
        assert meta[key].startswith(auth.ISSUER + "/"), key


def test_root_protected_resource_not_served(client):
    assert client.get("/.well-known/oauth-protected-resource").status_code == 404


def test_path_specific_protected_resource_served(client):
    for path in ("/.well-known/oauth-protected-resource/v1/mcp/triforce",
                 "/triforce-oauth/.well-known/oauth-protected-resource/v1/mcp/triforce"):
        response = client.get(path)
        assert response.status_code == 200, path
        body = response.json()
        assert body["resource"] == auth.RESOURCE
        assert body["authorization_servers"] == [auth.ISSUER]
        assert body["scopes_supported"] == ["mcp"]
