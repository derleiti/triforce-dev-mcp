# Public free chat

AI Adventure and the AILinuX website use separate scoped credentials and budgets.
Their model IDs come from the same server-side projection at GET /v1/client/models.
Both chat transports check that projection again. Private login and OCR entitlements
are separate. The WordPress REST and AJAX pickers must never fall back to /v1/models.

## Evidence

Discovery refreshes every ten minutes by default. Candidates must be chat capable
and have free serving permission. The first request asks for a JSON chat flag.
The second asks for OK. Both require HTTP 200 and a validated final answer.
The configuration response measures basic JSON compliance only. It grants no
tool, vision, role or price capability. Probes run directly against the requested
model. No provider fallback may supply evidence for a failed route.

Successful entries remain public until a failed heartbeat or loss of eligibility.
A user request can still trigger a temporary transport cooldown. A successful
user request cannot reinstate a failed heartbeat. New models are checked on
discovery. Retries and subsequent heartbeats become due after two hours and run
on the next refresh with available budget. Daily limits, the per-cycle request
limit, and provider backoff take precedence. Exhaustion defers without demotion.
Both stages consume a request each. At 48 requests per day, 13 models cannot all
receive twelve daily heartbeats. Check last heartbeat timestamps before raising
any limits. The scheduler never raises them automatically.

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
