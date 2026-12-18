# Public free chat

AI Adventure and the AILinuX website use separate scoped credentials and budgets.
Their model IDs come from the same server-side projection at GET /v1/client/models.
Both chat transports check that projection again. Private login and OCR entitlements
are separate. The WordPress REST and AJAX pickers must never fall back to /v1/models.

## Evidence

Discovery refreshes every ten minutes by default. A separate worker starts
a sweep on startup and at each full UTC hour. It uses the latest cached discovery
rows so slow provider GETs cannot shift the next tick. Each provider has a serial
queue. The hour marks the start of the sweep, not simultaneous dispatch.

New candidates enter at startup or on even UTC hours. Each must return HTTP 200
with a validated capabilities and tasks object, then HTTP 200 with a visible OK.
A current profile survives restarts. Active models get only the short OK request
once per hour, normally capped at eight tokens. Reasoning endpoints can use up
to 128 to accommodate internal thinking. If a heartbeat hits this limit or
returns reasoning alone, the next scheduled check allows up to 512 tokens for
that reasoning model. No extra request is made. The prompt stays "Reply only OK".
Failed entries retry both stages two
clock hours after the failed check. Missing or older schemas re-enter profiling.
No provider fallback may supply evidence for a failed route.

The JSON capability store persists public_profile and the check timestamps.
GET /v1/client/models and ModelRegistry.model_catalog expose the same fields.
The following example illustrates a single model's public metadata.

```json
{
  "verified_free_models": ["example/model"],
  "free_categories": {"chat":["example/model"], "dialogue":["example/model"]},
  "model_details": [{
    "id":"example/model",
    "categories":["chat","dialogue"],
    "verified_capabilities":["chat"],
    "reported_capabilities":["chat"],
    "public_profile":{
      "schema":1,"source":"self_report","capabilities":["chat"],"tasks":["dialogue"],
      "configured_at":1797429590,"heartbeat_at":1797429600,"next_heartbeat_at":1797433200
    }
  }]
}
```

Search by free_categories and use verified_capabilities for execution. Categories
combine verified labels and validated self-reports. A claim never grants tools,
vision, billing entitlement or permission. Timestamps are POSIX seconds. The
next heartbeat is the due time. A past due time indicates delayed verification.

Runtime cooldowns are independent. Only a failed heartbeat or loss of eligibility
removes a public entry. A successful user request cannot reinstate it. Each HTTP
request consumes a budget slot. Daily caps, per-sweep limits and provider backoff
defer work without demotion. Thirteen active models require 312 checks per day,
plus initial configuration and retries. A 48-request provider budget can only
sustain two already configured models hourly. Limits are never raised implicitly.

## Operator settings

* Ollama requires pinned local placement and discovered chat capability.
* OpenRouter requires a :free ID and zero pricing for all published charges.
  Requests disable provider fallback and cap prompt and completion prices at zero.
* NVIDIA requires the Build endpoint label, NVIDIA_PUBLIC_FREE_ENABLED and the
  exact full IDs in NVIDIA_PUBLIC_FREE_MODEL_IDS. Verify usage rights first.
* Gemini uses GOOGLE_AI_STUDIO_KEY and GEMINI_API_KEY independently. Studio wins
  duplicate IDs. Discovery follows page tokens. Verify every configured project
  has no paid overrun before setting TRIFORCE_GEMINI_FREE_CONFIRMED and exact
  TRIFORCE_GEMINI_FREE_MODEL_IDS. A new key may share another key's project quota.
* Mistral, Groq, Cerebras and Cloudflare require CAPABILITY_FREE_PROBE_CONFIRMED,
  exact CAPABILITY_FREE_PROBE_MODEL_IDS and exact PUBLIC_FREE_MODEL_IDS.
* Private automatic checks require explicit CAPABILITY_PRIVATE_PROBE_MODEL_IDS
  in available or full mode. Inventory the previous private / OCR set before
  rollout. Without that setting old private evidence may expire after 24 hours.
  Never add paid IDs to the free approval lists.

## Migration and rollback

Use one refresh writer per capability store. Back up the store and plugin first.
Old records have no two-stage evidence and enter as candidates. Warm the catalog
within remaining limits before switching production traffic. Check equality of
models, verified_free_models, and the website's projected IDs. Verify every
selected ID is accepted by both app chat paths. A missing credential or missing
catalog must fail closed. Do not copy test stores into production. To roll back,
restore the previous revisions and store snapshot with the writer stopped,
preserving daily budget usage. The Android branch is compatible with the earlier
verified_free_models field.

Provider documentation reviewed on 2026-12-16

* https://aistudio.google.com/api-reference/models/list-models
* https://ai.google.dev/gemini-api/docs/pricing
* https://ai.google.dev/gemini-api/docs/rate-limits
* https://docs.api.nvidia.com/nim/reference/llm-apis
* https://openrouter.ai/docs/api/reference/limits
* https://docs.ollama.com/capabilities/thinking
* https://developers.cloudflare.com/workers-ai/platform/pricing/

## Diagnose a missing model

Run `python -m app.services.free_catalog` under the service environment for a
read-only JSON report. It reads the local store and makes no inference requests.
Historical rows can include old IDs. Compare them with current discovery before
changing routing. Only the public projection establishes current eligibility.

* `public_check` records the last attempted profile or heartbeat, timestamp,
  HTTP status when known, and a controlled reason. Deferred checks preserve it.
* `rate_limited` does not prove a depleted daily quota. Look for an explicit
  `quota_exhausted`, or investigate `payment_required` separately. The legacy
  scheduling state groups HTTP 402 with quota errors for backoff only.
* Check key restrictions for `service_blocked`, model grants for
  `permission_denied`, and the route and model ID together for HTTP 404.
* `output_limit`, `reasoning_only`, `blocked_output`, `empty_output` and
  `invalid_profile` are distinct even on HTTP 200. No completion is logged.
* Dedicated extraction, decision, moderation, speech, image and tools-only
  models are excluded from generic chat probes even with old chat evidence.
  A dedicated label is metadata only. It never grants execution.

## Constrained sweeps

Pending admissions only need the first heartbeat for up to 24 hours after
successful profiling, including across UTC midnight. A failure invalidates the
profile immediately. Pending first heartbeats run before other due requests.
Remaining work rotates by least recent attempt across recoveries, initial checks
and established models. Check sweep counts for budget_blocked, cycle_limit,
cooldown or missing_config. A refused reservation leaves the shared slot intact.

For tool-free probes, use low reasoning effort on Mistral Large 4 and GLM 5.3
(including the verified aliases and Flash). NVIDIA Bolt uses enable_thinking
false. These are probe settings only. Re-evaluate the aliases on model changes.
See [Mistral reasoning](https://docs.mistral.ai/inference/conversations/reasoning)
and [NVIDIA Bolt](https://docs.api.nvidia.com/nim/reference/nvidia-nemotron-3_5-bolt-e4b-infer).

After bootstrap, the scheduler divides remaining provider requests by remaining
UTC slots, rounding down with a minimum target of one while budget remains.
A started admission may finish its second stage within the hard limits.
The paced metric counts models left for later sweeps. Eleven established IDs
sharing 48 daily slots get two checks per hour in rotation across the pool.
A per-model hourly guarantee requires adequate provider and global allowances.
