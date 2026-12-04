import asyncio
from pathlib import Path
from unittest.mock import patch

from app.services.aicoder_runner import AICoderRunResult
from app.services.tristar.agent_controller import AgentConfig, AgentController, AgentInstance, AgentType


def test_agent_config_runtime_roundtrip_surface():
    cfg = AgentConfig(agent_id="pilot", agent_type=AgentType.AICODER, name="Pilot", command=["/usr/bin/aicoder"], runtime="aicoder")
    assert cfg.to_dict()["runtime"] == "aicoder"


def test_call_agent_routes_aicoder_runtime_without_starting_legacy_process(tmp_path: Path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller._initialized = True
    controller.agents["pilot"] = AgentInstance(config=AgentConfig(
        agent_id="pilot", agent_type=AgentType.AICODER, name="Pilot", command=["/usr/bin/aicoder"], runtime="aicoder"
    ))

    async def fake_run_profile(agent_id, message, timeout_override=None, team_mode_override=None):
        return AICoderRunResult(profile_id=agent_id, status="success", response="OK", exit_code=0, run_id="r1")

    async def forbidden_start(*args, **kwargs):
        raise AssertionError("legacy start_agent must not be used for AICoder runtime")

    controller.start_agent = forbidden_start
    with patch("app.services.tristar.agent_controller.run_profile", fake_run_profile):
        result = asyncio.run(controller.call_agent("pilot", "hello", timeout=5))
    assert result["status"] == "success"
    assert result["response"] == "OK"
    assert result["run_id"] == "r1"


def test_start_agent_prepares_aicoder_without_legacy_process(tmp_path: Path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller._initialized = True
    controller.agents["pilot"] = AgentInstance(config=AgentConfig(
        agent_id="pilot", agent_type=AgentType.AICODER, name="Pilot", command=["/usr/bin/aicoder"], runtime="aicoder"
    ))
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    with patch("app.services.tristar.agent_controller.load_profile", return_value={"id": "pilot"}), \
         patch("app.services.tristar.agent_controller.prepare_instance_home", return_value=fake_home), \
         patch("app.services.tristar.agent_controller.apply_profile_state") as apply_state:
        result = asyncio.run(controller.start_agent("pilot"))
    assert result["status"] == "ready"
    assert result["runtime"] == "aicoder"
    assert controller.agents["pilot"].process is None
    assert controller.agents["pilot"].status.value == "ready"
    apply_state.assert_called_once()


def test_stop_agent_does_not_require_process_for_aicoder_runtime(tmp_path: Path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller._initialized = True
    instance = AgentInstance(config=AgentConfig(
        agent_id="pilot", agent_type=AgentType.AICODER, name="Pilot", command=["/usr/bin/aicoder"], runtime="aicoder"
    ))
    controller.agents["pilot"] = instance
    result = asyncio.run(controller.stop_agent("pilot"))
    assert result["status"] == "stopped"
    assert result["runtime"] == "aicoder"
    assert instance.status.value == "stopped"


def test_same_aicoder_agent_calls_are_serialized(tmp_path):
    import asyncio
    from unittest.mock import patch
    from app.services.aicoder_runner import AICoderRunResult
    from app.services.tristar.agent_controller import AgentController, AgentConfig, AgentInstance, AgentType

    controller = AgentController(str(tmp_path))
    controller._initialized = True
    controller.agents["pilot"] = AgentInstance(AgentConfig(agent_id="pilot", agent_type=AgentType.AICODER, name="Pilot", command=["/usr/bin/aicoder"], runtime="aicoder"))
    active = 0
    peak = 0

    async def fake_run(*args, **kwargs):
        nonlocal active, peak
        active += 1; peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return AICoderRunResult(profile_id="pilot", status="success", response="OK")

    async def main():
        with patch("app.services.tristar.agent_controller.run_profile", side_effect=fake_run), \
             patch("app.services.tristar.agent_controller.record_aicoder_run", return_value={"kind":"","emitted":False,"mailed":False}):
            await asyncio.gather(controller.call_agent("pilot", "one"), controller.call_agent("pilot", "two"))

    asyncio.run(main())
    assert peak == 1


def test_reconcile_adds_missing_standard_agents_and_preserves_custom(tmp_path):
    from app.services.tristar.agent_controller import DEFAULT_AGENTS
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller.agents["custom"] = AgentInstance(config=AgentConfig(
        agent_id="custom", agent_type=AgentType.AICODER, name="Custom", command=["/usr/bin/aicoder"], runtime="aicoder"
    ))
    changed = controller._reconcile_default_agents()
    expected = {row["agent_id"] for row in DEFAULT_AGENTS}
    assert expected.issubset(controller.agents)
    assert expected.issubset(set(changed))
    assert "custom" in controller.agents
    assert all(controller.agents[agent_id].config.runtime == "aicoder" for agent_id in expected)


def test_reconcile_migrates_builtin_runtime_without_overwriting_env(tmp_path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller.agents["claude-mcp"] = AgentInstance(config=AgentConfig(
        agent_id="claude-mcp", agent_type=AgentType.CLAUDE, name="Old", command=["/usr/local/bin/claude"],
        runtime="legacy", env={"PATH": "custom-path"}
    ))
    changed = controller._reconcile_default_agents()
    assert "claude-mcp" in changed
    assert controller.agents["claude-mcp"].config.runtime == "aicoder"
    assert controller.agents["claude-mcp"].config.env["PATH"] == "custom-path"


def test_ensure_builtin_profiles_creates_missing_only(tmp_path):
    import json
    from app.services.tristar.agent_controller import _ensure_builtin_aicoder_profiles
    root = tmp_path / "profiles"; root.mkdir()
    existing = root / "claude-mcp.json"
    existing.write_text(json.dumps({"id":"claude-mcp","model":"custom/model"}))
    created = _ensure_builtin_aicoder_profiles(root, workspace=str(tmp_path))
    assert "claude-mcp" not in created
    assert json.loads(existing.read_text())["model"] == "custom/model"
    assert "mistral-mcp" in created
    mistral = json.loads((root / "mistral-mcp.json").read_text())
    assert mistral["model"] == "mistral/mistral-medium-latest"
    assert mistral["system_prompt_source"] == "triforce"


def test_initialize_reconciles_defaults_and_profiles_in_own_data_dir(tmp_path):
    import json
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    asyncio.run(controller.initialize())
    try:
        assert "mistral-mcp" in controller.agents
        assert controller.agents["mistral-mcp"].config.runtime == "aicoder"
        profile = tmp_path / "agents" / "profiles" / "mistral-mcp.json"
        assert profile.exists()
        assert json.loads(profile.read_text())["model"] == "mistral/mistral-medium-latest"
    finally:
        asyncio.run(controller.shutdown())


def test_aicoder_profile_never_bypasses_runner(tmp_path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller._initialized = True
    controller.agents["gemini-mcp"] = AgentInstance(config=AgentConfig(
        agent_id="gemini-mcp", agent_type=AgentType.GEMINI, name="Gemini",
        command=["/home/zombie/workspace/triforce/triforce/bin/agy-triforce"],
        runtime="aicoder", working_dir=str(tmp_path),
    ))
    async def forbidden_create(*args, **kwargs):
        raise AssertionError("AICoder profile must not launch legacy CLI")
    async def fake_run(profile_id, prompt, **kwargs):
        return AICoderRunResult(profile_id=profile_id, status="success", response="NATIVE_OK")
    with patch("app.services.tristar.agent_controller.asyncio.create_subprocess_exec", forbidden_create), \
         patch("app.services.tristar.agent_controller.run_profile", fake_run), \
         patch("app.services.tristar.agent_controller.record_aicoder_run", return_value={}):
        for mode, prompt in [("auto", "lies README.md"), ("direct", "check status"), ("auto", "/direct check status")]:
            result = asyncio.run(controller.call_agent("gemini-mcp", prompt, timeout=45, execution_mode=mode))
            assert result["status"] == "success"
            assert result["response"] == "NATIVE_OK"
            assert result["routing"]["mode"] == "aicoder"


def test_native_cli_profile_explicit_team_routes_aicoder_single(tmp_path):
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    controller._initialized = True
    controller.agents["gemini-mcp"] = AgentInstance(config=AgentConfig(
        agent_id="gemini-mcp", agent_type=AgentType.GEMINI, name="Gemini",
        command=["/home/zombie/workspace/triforce/triforce/bin/agy-triforce"], runtime="aicoder",
        working_dir=str(tmp_path),
    ))
    seen = {}

    async def fake_run_profile(agent_id, message, **kwargs):
        seen.update(kwargs)
        return AICoderRunResult(profile_id=agent_id, status="success", response="TEAM_OK", exit_code=0)

    with patch("app.services.tristar.agent_controller.run_profile", fake_run_profile), \
         patch("app.services.tristar.agent_controller.record_aicoder_run", return_value={"kind":"","emitted":False,"mailed":False}):
        result = asyncio.run(controller.call_agent("gemini-mcp", "team run: refaktor das Modul", timeout=45))

    assert result["status"] == "success"
    assert result["routing"]["mode"] == "aicoder"
    assert seen["team_mode_override"] == "off"


def test_cli_agent_memory_records_lifecycle_without_prompt_leak(tmp_path):
    from unittest.mock import AsyncMock
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    secret_message = "Please review secret sample text test-secret"
    mocked = AsyncMock(return_value={"status": "success", "response": "private answer"})
    engine = type("Engine", (), {})()
    engine.settings = type("Settings", (), {
        "episodic_memory_enabled": True,
        "memory_record_enabled": True,
        "memory_project_id": "triforce",
    })()
    engine.record_event = AsyncMock(return_value={"status": "ok"})
    controller._call_agent_impl = mocked
    with patch("app.services.memory_trigger.get_memory_engine", return_value=engine):
        result = asyncio.run(controller.call_agent("claude-mcp", secret_message))
    assert result["status"] == "success"
    events = [c.args[0] for c in engine.record_event.await_args_list]
    assert [event.event_type for event in events] == ["task_started", "run_completed"]
    assert events[0].project_id == "triforce:agent:claude-mcp"
    assert "test-secret" not in str(events)
    assert "private answer" not in str(events)


def test_cli_agent_memory_failure_keeps_original_error(tmp_path):
    from unittest.mock import AsyncMock
    controller = AgentController(data_dir=str(tmp_path / "agents"))
    engine = type("Engine", (), {})()
    engine.settings = type("Settings", (), {
        "episodic_memory_enabled": True,
        "memory_record_enabled": True,
        "memory_project_id": "triforce",
    })()
    engine.record_event = AsyncMock(return_value={"status": "ok"})
    controller._call_agent_impl = AsyncMock(side_effect=ValueError("internal details"))
    with patch("app.services.memory_trigger.get_memory_engine", return_value=engine):
        import pytest
        with pytest.raises(ValueError, match="internal details"):
            asyncio.run(controller.call_agent("codex-mcp", "private"))
    events = [c.args[0] for c in engine.record_event.await_args_list]
    assert [event.event_type for event in events] == ["task_started", "exception_raised"]
    assert events[-1].error_type == "ValueError"
    assert "internal details" not in str(events)


def test_claude_mem_session_hooks_are_opt_in(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    controller = AgentController(str(tmp_path / 'agents'))
    engine = type('Engine', (), {})()
    engine.settings = type('Settings', (), {
        'episodic_memory_enabled': True, 'memory_record_enabled': True,
        'memory_project_id': 'triforce'})()
    engine.record_event = AsyncMock(return_value={'status': 'ok'})
    engine.provider = type('Provider', (), {
        'session_init': AsyncMock(return_value={'sessionDbId': 77}),
        'session_summarize': AsyncMock(return_value={'status': 'queued'})})()
    controller._call_agent_impl = AsyncMock(return_value={'status': 'success'})
    monkeypatch.setenv('TRIFORCE_CLAUDE_MEM_SESSION_SUMMARIES', 'true')
    with patch('app.services.memory_trigger.get_memory_engine', return_value=engine):
        result = asyncio.run(controller.call_agent('gemini-mcp', 'safe text'))
    assert result['status'] == 'success'
    args = engine.provider.session_init.await_args.args
    assert args[0].startswith('cli-')
    assert args[1] == 'triforce:agent:gemini-mcp'
    engine.provider.session_summarize.assert_awaited_once_with(args[0])


def test_local_summary_opt_in_requires_explicit_agent_allowlist(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from app.services.local_memory_queue import enqueue
    controller = AgentController(str(tmp_path / "agents"))
    engine = type("Engine", (), {})()
    engine.settings = type("Settings", (), {
        "episodic_memory_enabled": True, "memory_record_enabled": True,
        "memory_project_id": "triforce",
    })()
    engine.record_event = AsyncMock(return_value={"status": "ok"})
    controller._call_agent_impl = AsyncMock(return_value={"status": "success"})
    monkeypatch.setenv("TRIFORCE_LOCAL_MEMORY_SUMMARIES", "true")
    monkeypatch.delenv("TRIFORCE_LOCAL_MEMORY_AGENT_ALLOWLIST", raising=False)
    with patch("app.services.memory_trigger.get_memory_engine", return_value=engine), patch(
        "app.services.local_memory_queue.enqueue", wraps=enqueue
    ) as queued:
        asyncio.run(controller.call_agent("gemini-mcp", "metadata only"))
        queued.assert_not_called()
    monkeypatch.setenv("TRIFORCE_LOCAL_MEMORY_AGENT_ALLOWLIST", "gemini-mcp")
    with patch("app.services.memory_trigger.get_memory_engine", return_value=engine), patch(
        "app.services.local_memory_queue.enqueue", return_value={"status": "queued"}
    ) as queued:
        asyncio.run(controller.call_agent("gemini-mcp", "metadata only"))
        assert queued.call_count == 1
        asyncio.run(controller.call_agent("codex-mcp", "metadata only"))
        assert queued.call_count == 1


def test_native_pool_profiles_are_bounded_and_do_not_overwrite_operator(tmp_path):
    import json
    from app.services.tristar.agent_controller import NATIVE_POOL, _ensure_builtin_aicoder_profiles
    _ensure_builtin_aicoder_profiles(tmp_path, workspace=str(tmp_path))
    for agent_id, (model, _) in NATIVE_POOL.items():
        data = json.loads((tmp_path / (agent_id + '.json')).read_text())
        assert data['model'] == model
        assert data['enabled_tools'] == []
        assert data['tool_mode'] == 'off'
        assert data['team_mode'] == 'off'
    p = tmp_path / 'aicoder-nim.json'
    p.write_text('{"id":"aicoder-nim","model":"operator-choice"}')
    _ensure_builtin_aicoder_profiles(tmp_path)
    assert json.loads(p.read_text())['model'] == 'operator-choice'


def test_triforce_router_never_automatically_enables_team():
    from app.services.aicoder_task_router import classify_agent_task, AgentExecutionMode
    for mode, prompt in [("team", "test"), ("auto", "/team test"), ("auto", "repo-wide migration security regression deployment")]:
        assert classify_agent_task(prompt, requested_mode=mode, supports_direct=False).mode == AgentExecutionMode.AICODER
