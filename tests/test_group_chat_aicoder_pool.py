import json
from unittest.mock import AsyncMock

import pytest

from app.services import group_chat as gc
from app.services import aicoder_group_chat as agc


@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setattr(gc, 'GROUP_CHAT_DIR', tmp_path)
    return gc.GroupChatOrchestrator()


async def test_native_round_persists_and_remains_advisory(manager, monkeypatch):
    fake = AsyncMock(side_effect=lambda sid, pid, prompt: {'status': 'success', 'response': 'Result ' + pid, 'model': pid})
    monkeypatch.setattr(agc, 'advisory_inference', fake)
    session = manager.create_session('Public example: safe support policy')
    assert set(session.participants) == set(gc.NATIVE_PARTICIPANTS)
    result = await manager.start_discussion(session.id)
    assert result['phase'] == 'completed' and result['advisory_only']
    assert fake.await_count == 4
    assert sum(m.type == gc.MessageType.RESPONSE for m in session.messages) == 2
    loaded = gc.GroupChatOrchestrator().get_session(session.id)
    assert loaded.final_summary and len(loaded.messages) == len(session.messages)
    denied = await manager.assign_coding_task(session.id)
    assert denied['code'] == 'TASK_AUTHORITY_REQUIRED'
    assert fake.await_count == 4


async def test_native_round_failure_is_not_completed(manager, monkeypatch):
    async def fake(sid, pid, prompt):
        return {'status': 'error', 'error': 'unavailable'} if pid == 'aicoder-openai' else {'status': 'success', 'response': 'ok', 'model': pid}
    monkeypatch.setattr(agc, 'advisory_inference', fake)
    session = manager.create_session('Failure test')
    result = await manager.start_discussion(session.id)
    assert result['phase'] == 'failed' and not session.final_summary
    assert not session.pending_responses


async def test_legacy_replay_and_privileged_assignment_blocked(manager, monkeypatch):
    fake = AsyncMock(side_effect=AssertionError('legacy execution forbidden'))
    monkeypatch.setattr(manager, '_execute_via_cli', fake)
    session = manager.create_session('Old session', ['codex-mcp', 'gemini-lead'])
    assert 'error' in await manager.start_discussion(session.id)
    assert 'error' in await manager.assign_coding_task(session.id, 'codex-mcp')
    fake.assert_not_awaited()


async def test_unqualified_group_model_rejected(monkeypatch):
    monkeypatch.setattr(agc, 'load_profile', lambda _: {'model': 'account:claude/sonnet'})
    result = await agc.advisory_inference('test', 'aicoder-review', 'test')
    assert result['status'] == 'error'
