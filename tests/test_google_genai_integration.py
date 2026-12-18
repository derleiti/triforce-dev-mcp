from pathlib import Path

from app.services import google_genai


def test_canonical_gemini_key_wins(monkeypatch):
    monkeypatch.delenv("GOOGLE_GEMINI_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "canonical")
    monkeypatch.setenv("GEMINI_API_KEY", "legacy")
    monkeypatch.setenv("GOOGLE_API_KEY", "unrelated")
    assert google_genai.resolve_api_key() == "canonical"
    assert google_genai.configured_key_names() == ("GOOGLE_AI_STUDIO_KEY", "GEMINI_API_KEY")


def test_text_contents_uses_native_system_instruction():
    system, contents = google_genai.text_contents([
        {"role": "system", "content": "Be precise"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ])
    assert system == "Be precise"
    assert [item.role for item in contents] == ["user", "model"]
    assert contents[0].parts[0].text == "hello"


def test_production_code_no_longer_imports_legacy_google_sdk():
    root = Path(__file__).parents[1]
    offenders = []
    for path in (root / "app").rglob("*.py"):
        if "google.generativeai" in path.read_text(errors="ignore"):
            offenders.append(str(path.relative_to(root)))
    assert offenders == []


def test_requirements_use_supported_google_genai_sdk():
    root = Path(__file__).parents[1]
    requirements = (root / "requirements.txt").read_text()
    lock = (root / "requirements-lock-2.85-beta2.txt").read_text()
    from packaging.version import Version

    def sdk_pin(text):
        pins = [line.split("==", 1)[1].strip() for line in text.splitlines()
                if line.startswith("google-genai==")]
        assert len(pins) == 1, "google-genai must have one exact pin"
        return Version(pins[0])

    assert sdk_pin(requirements) == sdk_pin(lock)
    assert sdk_pin(requirements) >= Version("2.18.1")
    assert "google-generativeai" not in requirements
    assert "google-generativeai" not in lock


def test_ai_studio_key_is_canonical_for_gemini_and_explicit_resolver(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "legacy")
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "studio")
    assert google_genai.resolve_api_key() == "studio"
    assert google_genai.resolve_ai_studio_key() == "studio"


def test_generic_gemini_paths_do_not_use_ai_studio_media_key():
    root = Path(__file__).parents[1]
    provider = (root / "app/services/provider_chat.py").read_text()
    router = (root / "app/services/chat_router.py").read_text()
    assert 'resolve_api_key()' in provider
    assert '("GEMINI_API_KEY", "GOOGLE_GEMINI_KEY")' in router
    assert '("GEMINI_API_KEY", "GOOGLE_AI_STUDIO_KEY")' not in router


def test_triforce_keeps_manual_tool_execution_ownership():
    root = Path(__file__).parents[1]
    text = (root / "app/services/gemini_access.py").read_text()
    assert "AutomaticFunctionCallingConfig(disable=True)" in text
from types import SimpleNamespace

from app.routes import client_chat
from app.services import model_capabilities


def _entry(model_id):
    return SimpleNamespace(id=model_id, provider="gemini", availability="ok",
                           verified_capabilities=["chat"])


def _patch(monkeypatch):
    monkeypatch.setattr(client_chat, "provider_is_configured", lambda p: True)
    monkeypatch.setattr(client_chat.availability_service, "is_available", lambda m: True)
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "test-only")
    monkeypatch.setattr(model_capabilities, "get_store", lambda: SimpleNamespace(get=lambda _id: None))


def test_curated_gemini_blocked_without_free_attestation(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.delenv("TRIFORCE_GEMINI_FREE_CONFIRMED", raising=False)
    monkeypatch.delenv("TRIFORCE_GEMINI_FREE_MODEL_IDS", raising=False)
    assert client_chat.is_curated_model(_entry("gemini/gemini-2.5-flash-lite")) is False


def test_curated_gemini_allowed_only_documented_free_attested(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_CONFIRMED", "true")
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_MODEL_IDS", "gemini/gemini-2.5-flash-lite")
    assert client_chat.is_curated_model(_entry("gemini/gemini-2.5-flash-lite")) is True
    # Pro/preview never admitted even if attested by mistake.
    monkeypatch.setenv("TRIFORCE_GEMINI_FREE_MODEL_IDS", "gemini/gemini-3.1-pro-preview")
    assert client_chat.is_curated_model(_entry("gemini/gemini-3.1-pro-preview")) is False


def test_ai_studio_resolver_falls_back_to_single_gemini_key(monkeypatch):
    # End state after rotation: only GEMINI_API_KEY remains. Media paths
    # (native image / Imagen / Veo) resolve through resolve_ai_studio_key
    # and must keep working without GOOGLE_AI_STUDIO_KEY.
    monkeypatch.delenv("GOOGLE_AI_STUDIO_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GEMINI_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "rotated")
    assert google_genai.resolve_ai_studio_key() == "rotated"
    assert google_genai.configured_key_names() == ("GEMINI_API_KEY",)
