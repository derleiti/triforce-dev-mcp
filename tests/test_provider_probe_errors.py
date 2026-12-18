"""Provider probe error classification: models must not fall out of the
curated list for code-side reasons (410 retirements, per-model 403/429
provider cooldowns, reasoning empty-text, non-chat chat-probes)."""
import time

from app.services import model_capabilities as mc


def test_410_is_missing_not_transient_error():
    state, detail = mc.classify_http_status(410, "gone")
    assert state == mc.AVAIL_MISSING
    assert "410" in detail


def test_400_model_missing_markers():
    for body in ("model not found", "unknown model x", "does not exist"):
        assert mc.classify_http_status(400, body)[0] == mc.AVAIL_MISSING


def test_400_keeps_provider_snippet_for_diagnosis():
    state, detail = mc.classify_http_status(400, '{"error":"unsupported parameter max_tokens"}')
    assert state == mc.AVAIL_ERROR
    assert "unsupported parameter" in detail


def test_quota_markers_still_quota():
    assert mc.classify_http_status(400, "credit balance too low")[0] == mc.AVAIL_QUOTA
    assert mc.classify_http_status(429, "insufficient_quota")[0] == mc.AVAIL_QUOTA
    assert mc.classify_http_status(429, "slow down")[0] == mc.AVAIL_RATE_LIMITED
    assert mc.classify_http_status(403, "gated")[0] == mc.AVAIL_UNAUTHORISED


def test_message_text_parts_and_reasoning():
    assert mc._message_text({"content": "OK"}) == "OK"
    assert mc._message_text({"content": [{"type": "text", "text": "O"},
                                          {"type": "output_text", "text": "K"}]}) == "OK"
    assert mc._message_text({"content": None, "reasoning_content": "thinking"}) == ""
    assert mc._reasoning_text({"reasoning_content": "thinking"}) == "thinking"
    assert mc._message_text(None) == ""


def test_reasoning_models_get_token_headroom():
    assert mc.probe_max_tokens("groq/openai/gpt-oss-120b", {"chat"}, mc.MODE_AVAILABLE) == 1024
    assert mc.probe_max_tokens("mistral/glm-5-latest", {"chat", "reasoning"}, mc.MODE_AVAILABLE) == 1024
    assert mc.probe_max_tokens("mistral/mistral-small-latest", {"chat"}, mc.MODE_AVAILABLE) == 256


def test_non_chat_models_not_chat_probed():
    assert not mc.probeable_capabilities({"audio"})
    assert not mc.probeable_capabilities({"audio", "tools"})  # voxtral-tts
    assert not mc.probeable_capabilities({"moderation"})
    assert not mc.probeable_capabilities({"vision"})  # resnet classifier
    assert mc.probeable_capabilities({"chat"})
    assert mc.probeable_capabilities({"reasoning"})
    assert mc.probeable_capabilities({"embedding"})
    assert mc.probeable_capabilities({"ocr"})
    assert mc.probeable_capabilities({"chat", "vision", "audio_in"})


def test_permanent_errors_back_off_longer(tmp_path):
    store = mc.CapabilityStore(path=tmp_path / "store.json")
    now = time.time()
    for mid, detail in (("ollama/x:cloud", "HTTP 410 - model retired by provider"),
                        ("cloudflare/@cf/x", "HTTP 400 - bad request"),
                        ("nvidia/big", "timeout"),
                        ("groq/gpt-oss", "empty text output")):
        state = mc.AVAIL_MISSING if "410" in detail else mc.AVAIL_ERROR
        store.put(mc.CapabilityRecord(model_id=mid, provider=mid.split("/")[0],
                                      availability=state, availability_detail=detail,
                                      probed_at=now - 3600))
        assert not store.needs_probe(mid), mid
    store.put(mc.CapabilityRecord(model_id="mistral/ok", provider="mistral",
                                  availability=mc.AVAIL_OK, probed_at=now - 13 * 3600))
    assert store.needs_probe("mistral/ok")


class _Resp:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text
        self.headers = {}

    def json(self):
        return {}


class _Client:
    def __init__(self, status):
        self.status = status

    async def post(self, url, json=None, headers=None, timeout=None):
        return _Resp(self.status, "gated model" if self.status == 403 else "slow down")


async def test_per_model_403_429_no_provider_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    store = mc.CapabilityStore(path=tmp_path / "store.json")
    prober = mc.ModelProber(store=store, mode=mc.MODE_AVAILABLE)
    cfg = {"base": "https://example.invalid/v1", "env": "", "style": "openai", "key": "x"}
    for status in (403, 429):
        data, state, _ = await prober._request(
            _Client(status), "cloudflare", cfg, "m", "/chat/completions",
            {"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "OK"}]})
        assert data is None
        assert not store.provider_in_cooldown("cloudflare"), status
        assert "cloudflare" not in prober.blocked_providers
    # Account-wide quota still defers the provider.
    data, state, _ = await prober._request(
        _Client(402), "cloudflare", cfg, "m", "/chat/completions",
        {"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "OK"}]})
    assert state == mc.AVAIL_QUOTA
    assert store.provider_in_cooldown("cloudflare")
