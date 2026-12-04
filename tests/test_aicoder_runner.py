import asyncio
import json
import os
from pathlib import Path

from app.services.aicoder_runner import AICoderRunResult, AICoderRunner, parse_ndjson, prepare_instance_home, resolve_aicoder_launch


def test_resolve_aicoder_launch_source_uses_checkout_virtualenv(tmp_path: Path):
    root = tmp_path / "ai-coder"
    python = root / ".venv" / "bin" / "python"
    cli = root / "aicoder" / "cli.py"
    python.parent.mkdir(parents=True)
    cli.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n")
    cli.write_text("def main(): return 0\n")

    command, source_root = resolve_aicoder_launch(runner_mode="source", source_root=root)

    assert command == [str(python.resolve()), "-m", "aicoder.cli"]
    assert source_root == root.resolve()


def test_resolve_aicoder_launch_rejects_incomplete_source_checkout(tmp_path: Path):
    root = tmp_path / "ai-coder"
    root.mkdir()
    try:
        resolve_aicoder_launch(runner_mode="source", source_root=root)
    except FileNotFoundError as exc:
        assert ".venv/bin/python" in str(exc)
    else:
        raise AssertionError("incomplete source checkout must be rejected")


def test_runner_source_mode_uses_source_pythonpath_and_keeps_workspace_cwd(tmp_path: Path):
    root = tmp_path / "ai-coder"
    python = root / ".venv" / "bin" / "python"
    cli = root / "aicoder" / "cli.py"
    python.parent.mkdir(parents=True)
    cli.parent.mkdir(parents=True)
    # A tiny Python shim lets the test observe cwd/PYTHONPATH while accepting
    # the production '-m aicoder.cli agent ...' argument shape.
    python.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "print(json.dumps({'type':'result','status':'completed','response':os.getcwd() + '|' + os.environ.get('PYTHONPATH',''),'model':'m','error':''}))\n"
    )
    python.chmod(0o755)
    cli.write_text("def main(): return 0\n")
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    result = asyncio.run(AICoderRunner(runner_mode="source", source_root=root).run(
        profile_id="pilot", prompt="test", workspace=workspace, home=home, timeout=5,
    ))

    assert result.status == "success"
    cwd, pythonpath = result.response.split("|", 1)
    assert cwd == str(workspace.resolve())
    assert pythonpath.split(os.pathsep)[0] == str(root.resolve())


def test_parse_ndjson_keeps_structured_events_and_diagnostics():
    events, raw = parse_ndjson([
        json.dumps({"type": "run_start", "run_id": "r1"}),
        "diagnostic text",
        json.dumps({"type": "result", "status": "completed", "response": "OK"}),
    ])
    assert [item["type"] for item in events] == ["run_start", "result"]
    assert raw == ["diagnostic text"]


def test_prepare_instance_home_isolates_aicoder_state_and_links_provider_login(tmp_path: Path):
    source = tmp_path / "source"
    (source / ".config" / "ai-coder").mkdir(parents=True)
    (source / ".config" / "ai-coder" / "session.json").write_text('{"token":"secret"}')
    (source / ".config" / "ai-coder" / "state.json").write_text('{"selected_model":"x"}')
    (source / ".codex").mkdir()
    (source / ".claude.json").write_text('{"loggedIn":true}')
    (source / ".npm-global").mkdir()
    (source / ".local" / "bin").mkdir(parents=True)
    (source / ".local" / "share" / "uv" / "tools").mkdir(parents=True)

    home = prepare_instance_home("pilot", source_home=source, instance_root=tmp_path / "instances")

    assert (home / ".codex").is_symlink()
    assert (home / ".codex").resolve() == (source / ".codex").resolve()
    assert (home / ".claude.json").is_symlink()
    assert (home / ".claude.json").resolve() == (source / ".claude.json").resolve()
    assert (home / ".npm-global").is_symlink()
    assert (home / ".local" / "bin").is_symlink()
    assert (home / ".local" / "share" / "uv" / "tools").is_symlink()
    assert (home / ".config" / "ai-coder" / "session.json").read_text() == '{"token":"secret"}'
    assert not (home / ".config" / "ai-coder" / "state.json").is_symlink()
    assert (home / ".config" / "aicoder").is_dir()



def test_prepare_instance_home_refreshes_canonical_session(tmp_path: Path):
    source = tmp_path / "source"
    source_cfg = source / ".config" / "ai-coder"
    source_cfg.mkdir(parents=True)
    source_session = source_cfg / "session.json"
    source_session.write_text('{"token":"fresh-1"}')

    home = prepare_instance_home("pilot", source_home=source, instance_root=tmp_path / "instances")
    target = home / ".config" / "ai-coder" / "session.json"
    assert target.read_text() == '{"token":"fresh-1"}'

    source_session.write_text('{"token":"fresh-2"}')
    home2 = prepare_instance_home("pilot", source_home=source, instance_root=tmp_path / "instances")
    assert home2 == home
    assert target.read_text() == '{"token":"fresh-2"}'
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_runner_timeout_preserves_partial_events(tmp_path: Path):
    fake = tmp_path / "aicoder"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, time\n"
        "print(json.dumps({'type':'run_start','run_id':'r-timeout','model':'m'}), flush=True)\n"
        "print(json.dumps({'type':'model_start','run_id':'r-timeout','model':'m'}), flush=True)\n"
        "time.sleep(30)\n"
    )
    fake.chmod(0o755)
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    result = asyncio.run(AICoderRunner(str(fake)).run(
        profile_id="pilot", prompt="test", workspace=workspace, home=home, timeout=1,
    ))
    assert result.status == "timeout"
    assert result.run_id == "r-timeout"
    assert result.model == "m"
    assert result.event_summary()["event_count"] == 2
    assert result.event_summary()["model_requests"] == 1

def test_runner_normalizes_completed_result(tmp_path: Path):
    fake = tmp_path / "aicoder"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'type':'run_start','run_id':'r1','model':'m'}))\n"
        "print(json.dumps({'type':'final','response':'OK','model':'m'}))\n"
        "print(json.dumps({'type':'run_terminal','run_id':'r1','status':'completed','plan_id':'p1'}))\n"
        "print(json.dumps({'type':'result','status':'completed','response':'OK','model':'m','plan_id':'p1','error':''}))\n"
    )
    fake.chmod(0o755)
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    result = asyncio.run(AICoderRunner(str(fake)).run(
        profile_id="pilot", prompt="test", workspace=workspace, home=home, timeout=5,
    ))
    assert result.status == "success"
    assert result.response == "OK"
    assert result.run_id == "r1"
    assert result.plan_id == "p1"


def test_runner_timeout_kills_process_group(tmp_path: Path):
    fake = tmp_path / "aicoder"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    result = asyncio.run(AICoderRunner(str(fake)).run(
        profile_id="pilot", prompt="test", workspace=workspace, home=home, timeout=1,
    ))
    assert result.status == "timeout"


def test_runner_caller_cancellation_reaps_process_group(tmp_path: Path):
    fake = tmp_path / "aicoder"
    pid_file = tmp_path / "pid"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import os, time\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    fake.chmod(0o755)
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    async def exercise():
        task = asyncio.create_task(AICoderRunner(str(fake)).run(
            profile_id="pilot", prompt="test", workspace=workspace, home=home, timeout=60,
        ))
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.02)
        assert pid_file.exists(), "AICoder child did not start"
        pid = int(pid_file.read_text())
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("caller cancellation must propagate")

        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"cancelled AICoder child is still alive: pid={pid}")

    asyncio.run(exercise())


def test_apply_profile_state_updates_only_profile_owned_keys(tmp_path: Path):
    from app.services.aicoder_runner import apply_profile_state
    home = tmp_path / "home"
    cfg = home / ".config" / "ai-coder"
    cfg.mkdir(parents=True)
    (cfg / "state.json").write_text(json.dumps({"keep_me": 1, "approval_mode": "ask"}))
    apply_profile_state(home, {
        "model": "mistral/mistral-medium-latest",
        "approval_mode": "autopilot",
        "enabled_tools": ["code_read"],
        "workspace": "/tmp/project",
        "timeout": 90,
        "team_mode": "off",
    })
    state = json.loads((cfg / "state.json").read_text())
    assert state["keep_me"] == 1
    assert state["selected_model"] == "mistral/mistral-medium-latest"
    assert state["approval_mode"] == "autopilot"
    assert state["enabled_tools"] == ["code_read"]
    assert state["workspace_root"] == "/tmp/project"
    assert state["request_timeout"] == 90
    assert state["team_runtime_mode"] == "off"


def test_public_result_is_compact_but_events_remain_available():
    from app.services.aicoder_runner import AICoderRunResult
    result = AICoderRunResult(
        profile_id="pilot", status="success", response="OK", run_id="r1",
        events=[
            {"type": "tool_call", "name": "file_read"},
            {"type": "tool_result", "name": "file_read", "is_error": False},
            {"type": "performance_summary", "wall_ms": 123, "model_requests": 2},
            {"type": "run_terminal", "elapsed_ms": 123},
        ],
    )
    public = result.to_dict()
    assert "events" not in public
    assert public["event_summary"] == {
        "event_count": 4, "tool_calls": ["file_read"], "tool_call_count": 1,
        "tool_error_count": 0, "elapsed_ms": 123, "model_requests": 2,
    }
    assert result.to_dict(include_events=True)["events"] == result.events


def test_claude_account_run_strips_api_billing_env(tmp_path, monkeypatch):
    fake = tmp_path / "aicoder"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "bad = any(os.environ.get(k) for k in ('ANTHROPIC_API_KEY','ANTHROPIC_AUTH_TOKEN','ANTHROPIC_BASE_URL'))\n"
        "print(json.dumps({'type':'result','status':'completed' if not bad else 'failed','response':'OK' if not bad else '', 'model':'account:claude/sonnet','error':'' if not bad else 'leaked'}))\n"
    )
    fake.chmod(0o755)
    ws = tmp_path / "ws"; home = tmp_path / "home"; ws.mkdir(); home.mkdir()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "must-not-leak")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")
    result = asyncio.run(AICoderRunner(str(fake)).run(profile_id="pilot", prompt="x", workspace=ws, home=home, timeout=5, model="account:claude/sonnet"))
    assert result.status == "success"
    assert result.response == "OK"



def _configure_idle_provider_test(monkeypatch, tmp_path: Path, *, profile_cursor: int = 1):
    from app.services.tristar import idle_worker

    state_file = tmp_path / "idle-state.json"
    state_file.write_text(json.dumps({"profile_cursor": profile_cursor, "catalogue_cursor": 0}), encoding="utf-8")
    monkeypatch.setattr(idle_worker, "_AUTH_DEFERRED", {})
    monkeypatch.setattr(idle_worker, "STATE_FILE", state_file)
    monkeypatch.setattr(idle_worker, "STATE_LOCK_FILE", tmp_path / "idle-state.lock")
    monkeypatch.setattr(idle_worker, "workspace_fingerprint", lambda workspace: "stable-fingerprint")
    snapshot = tmp_path / "snapshot"

    def create_snapshot(_workspace):
        snapshot.mkdir(exist_ok=True)
        return snapshot

    def prepare_home(profile_id):
        home = tmp_path / "homes" / profile_id
        home.mkdir(parents=True, exist_ok=True)
        return home

    monkeypatch.setattr(idle_worker, "DEFAULT_PROFILES", ("codex-mcp", "claude-mcp", "gemini-mcp", "opencode-mcp"))
    models = {
        "codex-mcp": "account:chatgpt/gpt-5.6-terra",
        "claude-mcp": "account:claude/sonnet",
        "gemini-mcp": "account:gemini/gemini-3.8-flash-high",
        "opencode-mcp": "mistral/mistral-medium-latest",
    }
    monkeypatch.setattr(idle_worker, "create_snapshot", create_snapshot)
    monkeypatch.setattr(idle_worker, "prepare_instance_home", prepare_home)
    monkeypatch.setattr(idle_worker, "apply_profile_state", lambda home, profile: None)
    monkeypatch.setattr(idle_worker, "load_profile", lambda profile_id: {"id": profile_id, "model": models[profile_id]})
    async def quota_available(provider, **kwargs):
        return {"provider": provider, "quota_exhausted": False, "quota_retry_after_seconds": 0, "quota_reset_at": "", "supported": True}
    monkeypatch.setattr(idle_worker, "query_account_provider_quota", quota_available)
    monkeypatch.setenv("TRISTAR_IDLE_COOLDOWN_SECONDS", "0")
    return idle_worker


def test_idle_auto_rotation_skips_exhausted_gemini_without_launching_provider(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=2)
    calls = []

    async def quota_exhausted(provider, **kwargs):
        assert provider == "gemini"
        return {
            "provider": "gemini", "quota_exhausted": True,
            "quota_retry_after_seconds": 3600,
            "quota_reset_at": "2026-09-17T05:53:14+02:00", "supported": True,
        }

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="success", model=kwargs["model"],
                response="STATUS: CLEAN\nNEXT_SAFE_WORK: NONE",
            )

    monkeypatch.setattr(idle_worker, "query_account_provider_quota", quota_exhausted)
    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, timeout=5))

    assert calls == ["mistral/mistral-medium-latest"]
    assert outcome["status"] == "success"
    assert outcome["profile_id"] == "opencode-mcp"
    assert outcome["attempted_profiles"] == ["gemini-mcp", "opencode-mcp"]


def test_idle_explicit_gemini_quota_exhaustion_fails_fast(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=0)
    calls = []

    async def quota_exhausted(provider, **kwargs):
        return {"provider": provider, "quota_exhausted": True, "quota_retry_after_seconds": 120, "quota_reset_at": "", "supported": True}

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            raise AssertionError("exhausted provider must not be launched")

    monkeypatch.setattr(idle_worker, "query_account_provider_quota", quota_exhausted)
    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, profile_id="gemini-mcp", timeout=5))

    assert calls == []
    assert outcome["status"] == "error"
    assert "quota exhausted" in outcome["error"].lower()
    assert outcome["attempted_profiles"] == ["gemini-mcp"]


def test_idle_auto_rotation_falls_back_after_linked_account_failure(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=1)
    calls = []

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"].startswith("account:claude/"):
                return AICoderRunResult(
                    profile_id=kwargs["profile_id"], status="failed", model=kwargs["model"],
                    error="claude account client failed (exit 1); verify the linked account",
                )
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="success", model=kwargs["model"],
                response="STATUS: CLEAN\nNEXT_SAFE_WORK: NONE",
            )

    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, timeout=5))

    assert calls == ["account:claude/sonnet", "account:gemini/gemini-3.8-flash-high"]
    assert outcome["status"] == "success"
    assert outcome["profile_id"] == "gemini-mcp"
    assert outcome["attempted_profiles"] == ["claude-mcp", "gemini-mcp"]


def test_idle_auto_rotation_falls_back_after_oauth_expired(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=1)
    calls = []

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"].startswith("account:claude/"):
                return AICoderRunResult(
                    profile_id=kwargs["profile_id"], status="error", model=kwargs["model"],
                    error="Claude OAuth login expired; reconnect the Claude account",
                )
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="success", model=kwargs["model"],
                response="STATUS: CLEAN\nNEXT_SAFE_WORK: NONE",
            )

    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, timeout=5))

    assert calls == ["account:claude/sonnet", "account:gemini/gemini-3.8-flash-high"]
    assert outcome["status"] == "success"
    assert outcome["profile_id"] == "gemini-mcp"
    assert outcome["attempted_profiles"] == ["claude-mcp", "gemini-mcp"]


def test_idle_auto_rotation_falls_back_after_cli_token_expired(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=1)
    calls = []

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"].startswith("account:claude/"):
                return AICoderRunResult(
                    profile_id=kwargs["profile_id"], status="error", model=kwargs["model"],
                    error="Claude OAuth login expired; reconnect the Claude account",
                )
            if kwargs["model"].startswith("account:gemini/"):
                return AICoderRunResult(
                    profile_id=kwargs["profile_id"], status="error", model=kwargs["model"],
                    error="Gemini login required",
                )
            if kwargs["model"] == "mistral/mistral-medium-latest":
                return AICoderRunResult(
                    profile_id=kwargs["profile_id"], status="error", model=kwargs["model"],
                    error="Token expired. Please re-login: aicoder setup",
                )
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="success", model=kwargs["model"],
                response="STATUS: CLEAN\nNEXT_SAFE_WORK: NONE",
            )

    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, timeout=5))

    assert calls == [
        "account:claude/sonnet",
        "account:gemini/gemini-3.8-flash-high",
        "mistral/mistral-medium-latest",
        "account:chatgpt/gpt-5.6-terra",
    ]
    assert outcome["status"] == "success"
    assert outcome["profile_id"] == "codex-mcp"
    assert outcome["attempted_profiles"] == ["claude-mcp", "gemini-mcp", "opencode-mcp", "codex-mcp"]


def test_idle_explicit_profile_does_not_fallback(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=0)
    calls = []

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="failed", model=kwargs["model"],
                error="claude account client failed (exit 1); verify the linked account",
            )

    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, profile_id="claude-mcp", timeout=5))

    assert calls == ["account:claude/sonnet"]
    assert outcome["status"] == "failed"
    assert outcome["attempted_profiles"] == ["claude-mcp"]


def test_idle_internal_failure_does_not_switch_provider(tmp_path: Path, monkeypatch):
    idle_worker = _configure_idle_provider_test(monkeypatch, tmp_path, profile_cursor=1)
    calls = []

    class FakeRunner:
        async def run(self, **kwargs):
            calls.append(kwargs["model"])
            return AICoderRunResult(
                profile_id=kwargs["profile_id"], status="failed", model=kwargs["model"],
                error="merge validation failed: regression test mismatch",
            )

    monkeypatch.setattr(idle_worker, "AICoderRunner", FakeRunner)
    outcome = asyncio.run(idle_worker.run_idle_once(workspace=tmp_path, timeout=5))

    assert calls == ["account:claude/sonnet"]
    assert outcome["status"] == "failed"
    assert outcome["attempted_profiles"] == ["claude-mcp"]
