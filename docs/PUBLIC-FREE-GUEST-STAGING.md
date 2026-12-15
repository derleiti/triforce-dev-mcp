# Public free guest inference (staged, not enabled)
Owner has confirmed free-only accounts. Production activation still requires
separate approval and verification of provider-side zero-overage enforcement.
No production config, key, service or deployment is changed by this branch.

OpenRouter: exact :free aliases only, fresh registry price classification
catalog_free, chat capability, availability gate and explicit allowlist.
No automatic router, no paid fallback. NVIDIA retains existing explicit
public entitlement, Build label, fresh successful capability probe and
availability requirements, with an additional mandatory guest budget.

Both chat paths reserve request capacity atomically in shared Redis before
dispatch. Use a single shared Redis across all serving nodes; local Redis
per node does not provide a fleet-wide cap. No reservation refunds.
Configure persistence, non-eviction and restricted access for this budget
store before activation. Per-provider RPM and UTC day caps must be below
provider account quotas, taking other consumers into account. Provider-side
hard zero-overage enforcement is essential; application rate limits are
not billing guarantees. On Redis errors no inference is dispatched.
Text only, 64 KiB input maximum, 4096 output tokens maximum.

Required config (names only):
- TRIFORCE_GUEST_BUDGET_REDIS_URL
- TRIFORCE_GUEST_OPENROUTER_ZERO_OVERAGE_CONFIRMED=1
- TRIFORCE_GUEST_OPENROUTER_MODEL_IDS (explicit reviewed IDs)
- TRIFORCE_GUEST_OPENROUTER_RPM / TRIFORCE_GUEST_OPENROUTER_DAILY
- TRIFORCE_GUEST_NVIDIA_ZERO_OVERAGE_CONFIRMED=1
- TRIFORCE_GUEST_NVIDIA_RPM / TRIFORCE_GUEST_NVIDIA_DAILY
- existing NVIDIA_PUBLIC_FREE_ENABLED and NVIDIA_PUBLIC_FREE_MODEL_IDS
- existing server-side credentials, never in the app or Git

Pre-deploy: verify account hard limits, shared Redis and exact model list;
run isolated mock tests and Redis integration/concurrency tests; confirm
upstream zero-price routing contract and no paid fallback; review branch;
obtain owner approval. Disable flags to rollback. No live inference in
these tests. Catalog price labels do not establish successful inference.
NVIDIA cannot be made eligible solely from a Build catalog label.
