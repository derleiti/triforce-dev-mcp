"""Regression coverage for an explicit, transport-independent Helper resume."""
import asyncio
from types import SimpleNamespace

from app.mcp.workspace_tool_contract import AIHELPER_PAIR_TOOL
from app.services import mcp_workspace_bridge as bridge


def _request():
    return SimpleNamespace(
        state=SimpleNamespace(mcp_session_id="new-transport"),
        headers={},
    )


def test_pair_contract_supports_explicit_resume():
    assert "workspace_token" in AIHELPER_PAIR_TOOL["inputSchema"]["properties"]


def test_reconnect_attaches_existing_lease_with_proven_credential(monkeypatch):
    monkeypatch.setattr(bridge, "get_workspace_lease", lambda _sid: None)
    calls = []

    def claim(token, sid):
        calls.append((token, sid))
        return {
            "session_id": sid, "lease_id": "test-lease", "mode": "read_only",
            "connection": SimpleNamespace(closed=False),
            "transport_state": "online", "capabilities": ["computer_observe"],
            "resume_token": token,
        }

    monkeypatch.setattr(bridge, "claim_workspace_with_resume_token", claim)
    result = asyncio.run(bridge.call_workspace_tool(
        _request(), "aihelper_pair",
        {"action": "reconnect", "workspace_token": "test-resume-credential", "wait_seconds": 0},
    ))
    assert calls == [("test-resume-credential", "new-transport")]
    assert result["structuredContent"]["connected"] is True
    assert result["structuredContent"]["access_mode"] == "read_only"
    assert result["structuredContent"]["workspace_token"] == "test-resume-credential"


def test_reconnect_rejects_bad_resume_without_claiming_another_code(monkeypatch):
    monkeypatch.setattr(bridge, "get_workspace_lease", lambda _sid: None)

    def rejected(_token, _sid):
        raise ValueError("invalid")

    monkeypatch.setattr(bridge, "claim_workspace_with_resume_token", rejected)
    result = asyncio.run(bridge.call_workspace_tool(
        _request(), "aihelper_pair",
        {"action": "reconnect", "workspace_token": "expired-test-credential", "wait_seconds": 0},
    ))
    assert result["structuredContent"]["code"] == "AIHELPER_RESUME_INVALID"
    assert "expired-test-credential" not in str(result)


def test_reconnect_without_affinity_or_credential_fails_closed(monkeypatch):
    monkeypatch.setattr(bridge, "get_workspace_lease", lambda _sid: None)
    result = asyncio.run(bridge.call_workspace_tool(
        _request(), "aihelper_pair", {"action": "reconnect", "wait_seconds": 0},
    ))
    assert result["structuredContent"]["code"] == "AIHELPER_LEASE_REQUIRED"
