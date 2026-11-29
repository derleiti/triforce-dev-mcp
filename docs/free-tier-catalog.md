# Login-aware Free catalog, 2026-11-29

The existing `GET /v1/client/models`, `POST /v1/client/chat` and
`POST /v1/client/chat/stream` contracts remain compatible for guest,
registered, Pro and Enterprise clients. Authentication remains signed
JWT-based; X-User-ID cannot grant entitlement. The full account catalog
and upstream price evidence are separate. Legacy routes are NOT a
zero-cost guarantee; their existing tier routing remains unchanged
except the explicit Google free choices and OpenRouter price caps.

New optional request: `GET /v1/client/models?free_only=true`. Check
`free_only: true` and `free_policy_version` in the response before relying
on the new contract. Per-model `cost_basis`, `strict_free_eligible` and
existing `free_badge` distinguish cost evidence from `availability`.
An unknown generation status is not a successful probe. Only manual
explicit requests are supported; no background probes are added.
Send `free_only: true` and an explicit model ID in either chat endpoint
to enforce the same login-aware restriction again before dispatch.
There is no model substitution on this path. Ollama cloud tags do not
establish free pricing and are excluded. Pinned mesh-hosted models
may consume federation resources and are labeled separately.

Registered / paying logins can select the explicit zero-price OpenRouter
variants (catalog price evidence must agree with the :free ID or free
router) and the two Google-hosted Gemma 4 variants if discovered/configured.
OpenRouter requests use a zero prompt/completion price cap; no paid model
fallback is configured. Public NIM authorization is unchanged.
The guest catalog and quota are unchanged; strict guest catalog can be
empty until a safe guest route has been configured.

## Account-dependent quota
Gemini Flash, Groq and selected Workers AI models need operator evidence
of a no-overage account/project, permitted usage and remaining quota.
Exact documented candidates are in free_catalog_policy.py. An operator
may explicitly attest the exact IDs and expiry (max 31 days):
TRIFORCE_FREE_QUOTA_MODEL_IDS=gemini/gemini-3.8-flash,groq/openai/gpt-oss-120b
TRIFORCE_FREE_QUOTA_VALID_UNTIL=YYYY-MM-DD

This is an operator attestation, not an automatic billing audit or quota
reservation system. Do not set these variables on paid/unknown plans.
Gemini uses the existing canonical AI Studio key resolver; a separately
configured key is not another guaranteed quota. Attested Google requests
never retry a different key on auth failure. Gemini 4 Argon/Neon and
other unlisted models are not admitted by this declaration. NIM Free
Endpoint labels, Mistral/HF/Cerebras listings and Ollama Cloud tags are
not automatically declared zero cost.

Current docs checked 2026-11-29:
- https://ai.google.dev/gemini-api/docs/pricing (Gemma 4 free-only; selected Flash models free on Free tier)
- https://console.groq.com/docs/rate-limits
- https://openrouter.ai/collections/free-models
- https://openrouter.ai/blog/tutorials/how-to-get-the-lowest-cost-llm-inference-on-openrouter/
- https://developers.cloudflare.com/workers-ai/platform/pricing/

Existing AICoder clients can continue consuming the authoritative
models list with model_details; they do not need a new login format.
Strict clients must negotiate the new contract. No upstream billing
settings or production credentials were modified by these tests.
