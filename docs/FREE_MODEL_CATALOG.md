# Free model catalog and shared client quota

The client API retains its existing model IDs, authorization, `models` and
`model_details` response fields. AICoder and AILinux Client should consume
these fields, not infer free entitlement from a provider name. Copa OCR uses
its own `/v1/client/ocr` endpoints and independent product entitlement and
monthly demo quota; it is not part of the chat token ledger.

## Billing policy

OpenRouter explicit `:free` chat IDs (or `openrouter/free` when present with
verified pricing) require a fresh catalog row with zero prompt and completion
prices, all published charges zero, and text output. Pricing freshness is 15
minutes. The adapter sets zero maximum prompt, completion, request and image
prices, disables endpoint fallback, requests text output and disables known
optional plugins. Operator must confirm that account-level enforced plugins do
not override these settings. A positive reported cost or unexpected model ID
is an error. Unknown availability is not proof of successful inference.

Direct account-based providers require explicit operator confirmation via
`TRIFORCE_<PROVIDER>_FREE_CONFIRMED=1` and exact comma-separated model IDs in
`TRIFORCE_<PROVIDER>_FREE_MODEL_IDS`. Supported prefixes: OLLAMA, MISTRAL, GROQ,
CEREBRAS, CLOUDFLARE, HUGGINGFACE, GEMINI. Enable only after verifying the actual
account/project, zero-cost limits and permitted use; never use an API key or
provider label as proof. Gemini has an additional conservative model allowlist.
NVIDIA direct uses its existing explicit public entitlement and fresh probe
requirements. xAI/Grok is not enabled as a free API provider. OpenRouter guest
access is opt-in via `TRIFORCE_OPENROUTER_GUEST_ENABLED=1`. Otherwise a guest
catalog can be empty if no provider is confirmed. Paid tiers retain their
existing model permissions. Local approved models remain registered-only.

## Quota and deployment

Guest: 50,000 tokens/day shared anonymous pool. Registered: 100,000 tokens/day
per authenticated identity across client chat, streaming and file analysis.
SQLite reservations are atomic and persistent on one host; an unknown outcome
or streaming response without authoritative usage retains the reservation.
Prompt reservation uses a conservative byte estimate, not a provider tokenizer;
large image inputs can exceed the available budget. Do not advertise this as a
mesh-wide ledger or a guarantee of upstream provider quota. Configure a shared
ledger or ensure all free requests go through one authoritative host before
multi-gateway rollout. Existing Pro/Enterprise accounting stays unchanged.

Release gates: review account plugin settings and provider allowances, merge
existing replica-routing work without losing local inventory, run integration
and client checks, verify zero-cost live requests, then deploy with rollback.

## Verification (2026-11-29)

- TriForce selected regression/contract suite: 159 passed (27 new policy/quota tests).
- AICoder selected client tests: 127 passed, plus 38 subtests.
- Copa OCR auth and OCR worker: 22 passed.
- AILinux Client catalog metadata: 1 passed.
- Tests use isolated state and simulated providers; no live paid inference.
- NeuralFX live integration and production deployment not yet verified.
