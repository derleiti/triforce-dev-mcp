"""S2 regression tests: invite-gated registration + owner-only integrations.

Dummy invite/password values are assembled at runtime; no real or hardcoded
code from the removed source list appears here.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.routes import client_auth
from app.utils.mcp_security import is_tool_allowed, is_trusted_integration_request

INVITE = "-".join(["dummy", "invite", "s2", "42"])
PRO_INVITE = "-".join(["dummy", "pro", "invite", "s2", "42"])
PASSWORD = "-".join(["dummy", "password", "s2"])


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(client_auth, "USER_REGISTRY", {})
    monkeypatch.setattr(client_auth, "CLIENT_REGISTRY", {})
    monkeypatch.setattr(client_auth, "ACTIVE_SESSIONS", {})
    monkeypatch.setattr(client_auth, "save_user_to_file", lambda email, data: True)
    monkeypatch.delenv("TRIFORCE_REGISTRATION_INVITE_CODES", raising=False)
    monkeypatch.delenv("TRIFORCE_OWNER_ALLOWLIST", raising=False)
    monkeypatch.delenv("ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("ADMIN_USER_IDS", raising=False)
    monkeypatch.delenv("MCP_OAUTH_USER", raising=False)


def _register(email="new@example.test", **kw):
    return client_auth.UserRegisterRequest(email=email, password=PASSWORD, **kw)


@pytest.mark.asyncio
async def test_register_fails_closed_without_invite_configuration():
    with pytest.raises(HTTPException) as exc:
        await client_auth.user_register(_register(invite_code=INVITE))
    assert exc.value.status_code == 403
    assert client_auth.USER_REGISTRY == {}


@pytest.mark.asyncio
async def test_register_rejects_missing_and_wrong_invite(monkeypatch):
    monkeypatch.setenv("TRIFORCE_REGISTRATION_INVITE_CODES", INVITE)
    for kw in ({}, {"invite_code": INVITE + "-wrong"}):
        with pytest.raises(HTTPException) as exc:
            await client_auth.user_register(_register(**kw))
        assert exc.value.status_code == 403
    assert client_auth.USER_REGISTRY == {}


@pytest.mark.asyncio
async def test_register_with_invite_and_legacy_beta_field(monkeypatch):
    monkeypatch.setenv(
        "TRIFORCE_REGISTRATION_INVITE_CODES", f"{INVITE},{PRO_INVITE}=pro"
    )
    created = await client_auth.user_register(_register(invite_code=INVITE))
    assert created.success is True and created.tier == "registered"
    pro = await client_auth.user_register(
        _register(email="pro@example.test", beta_code=PRO_INVITE)
    )
    assert pro.tier == "pro"


@pytest.mark.asyncio
async def test_invite_cannot_grant_enterprise(monkeypatch):
    monkeypatch.setenv("TRIFORCE_REGISTRATION_INVITE_CODES", f"{INVITE}=enterprise")
    with pytest.raises(HTTPException) as exc:
        await client_auth.user_register(_register(invite_code=INVITE))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_google_new_account_gated_existing_account_unaffected(monkeypatch):
    monkeypatch.setattr(
        client_auth,
        "verify_google_credential",
        lambda credential: {"email": "g@example.test", "name": "G", "sub": "s1"},
    )
    with pytest.raises(HTTPException) as exc:
        await client_auth.google_login(client_auth.GoogleLoginRequest(credential="x" * 64))
    assert exc.value.status_code == 403

    monkeypatch.setenv("TRIFORCE_REGISTRATION_INVITE_CODES", INVITE)
    created = await client_auth.google_login(
        client_auth.GoogleLoginRequest(credential="x" * 64, invite_code=INVITE)
    )
    assert created.tier == "registered"

    # Existing account: no invite configured/needed any more.
    monkeypatch.delenv("TRIFORCE_REGISTRATION_INVITE_CODES")
    again = await client_auth.google_login(
        client_auth.GoogleLoginRequest(credential="x" * 64)
    )
    assert again.email == "g@example.test"


@pytest.mark.asyncio
async def test_login_auto_register_requires_invite(monkeypatch):
    monkeypatch.setattr(client_auth, "ALLOW_AUTO_REGISTER", True)
    monkeypatch.setattr(client_auth, "verify_wordpress_login", lambda e, p: None)
    monkeypatch.setenv("TRIFORCE_REGISTRATION_INVITE_CODES", INVITE)
    with pytest.raises(HTTPException) as exc:
        await client_auth.user_login(
            client_auth.UserLoginRequest(email="auto@example.test", password=PASSWORD)
        )
    assert exc.value.status_code == 403
    login = await client_auth.user_login(
        client_auth.UserLoginRequest(
            email="auto@example.test", password=PASSWORD, invite_code=INVITE
        )
    )
    assert login.tier == "registered"
    assert login.mcp_admin is False


@pytest.mark.asyncio
async def test_existing_local_user_login_unaffected():
    client_auth.USER_REGISTRY["old@example.test"] = {
        "password_hash": client_auth.hash_secret(PASSWORD),
        "tier": "pro",
        "name": "Old",
    }
    login = await client_auth.user_login(
        client_auth.UserLoginRequest(email="old@example.test", password=PASSWORD)
    )
    assert login.tier == "pro" and login.token


def _request(method, user, authority=None):
    state = SimpleNamespace(
        mcp_auth_method=method,
        mcp_auth_user=user,
        mcp_auth_full_access=False,
        mcp_authority_role=authority,
    )
    return SimpleNamespace(
        state=state, headers={}, client=SimpleNamespace(host="203.0.113.10")
    )


def test_self_registered_member_cannot_reach_owner_integrations():
    member = _request("jwt", "stranger@example.test", "human_member")
    for tool in ("mail_inbox", "mail_send", "n8n_mcp_call", "wp_list_posts"):
        assert is_tool_allowed(tool, member, {}) is False, tool
    # Global/workspace surface for authenticated members is unchanged.
    assert is_tool_allowed("chat", member, {}) is True
    assert is_tool_allowed("memory_store", member, {}) is True


def test_owner_and_admin_authority_reach_owner_integrations():
    for authority in ("human_owner", "human_admin"):
        owner = _request("jwt", "owner@example.test", authority)
        assert is_trusted_integration_request(owner) is True
        assert is_tool_allowed("mail_inbox", owner, {}) is True
        assert is_tool_allowed("n8n_mcp_call", owner, {}) is True


def test_owner_allowlist_and_owner_credential(monkeypatch):
    bridge = _request("bearer", "bridge-service")
    assert is_tool_allowed("mail_inbox", bridge, {}) is False
    monkeypatch.setenv("TRIFORCE_OWNER_ALLOWLIST", "bridge-service")
    assert is_tool_allowed("mail_inbox", bridge, {}) is True

    monkeypatch.delenv("TRIFORCE_OWNER_ALLOWLIST")
    monkeypatch.setenv("ADMIN_EMAIL", "root@example.test")
    assert is_tool_allowed(
        "mail_inbox", _request("jwt", "root@example.test", "human_member"), {}
    ) is True

    owner_user = "-".join(["dummy", "owner", "user"])
    monkeypatch.setenv("MCP_OAUTH_USER", owner_user)
    assert is_tool_allowed("mail_inbox", _request("basic", owner_user), {}) is False
    assert is_tool_allowed("mail_inbox", _request("basic", "someone-else"), {}) is False


def test_public_guest_keeps_only_allowed_server_capabilities():
    guest = _request("public_guest", "public_guest")
    assert is_tool_allowed("chat", guest, {}) is True
    assert is_tool_allowed("search", guest, {}) is True
    assert is_tool_allowed("status", guest, {}) is False
    assert is_tool_allowed("mail_inbox", guest, {}) is False
    assert is_tool_allowed("memory_store", guest, {}) is False
    assert is_tool_allowed("shell", guest, {}) is False
