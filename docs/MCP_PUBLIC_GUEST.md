# Public MCP guest policy

Credential-less workspace transports advertise a small server surface:
models, bounded public web search, one-page crawl, and chat only when a
self-hosted model is explicitly configured. Global status, logs, shared memory,
owner integrations, and unrelated cloud tools are not in the guest catalogue or
semantic inventories. Authenticated Dev and other authenticated clients are
unchanged.

Workspace status and pairing remain available. Helper schemas and legacy
aliases appear only where the current lease and advertised capabilities grant
them. The canonical Helper schemas and fingerprints are unchanged. Pairing,
reconnect and disconnect signal notifications/tools/list_changed on initialized
sessions. Clients that cache the pre-pair list and ignore these notifications
may need to refresh tool discovery or reconnect.

A single shared Redis admission operation charges valid calls before invoking
the backend. Fixed windows last 60 seconds: maximum 20 combined calls, 8 chat,
15 search, and 3 crawl. New sessions and aliases do not create new buckets.
Quota denial gives MCP_GUEST_RATE_LIMIT with retry_after; Redis errors fail
closed with MCP_GUEST_BUDGET_UNAVAILABLE. There is no process-local fallback.
A cluster-wide ceiling requires all ingress nodes to use the same Redis;
separate databases have separate ceilings. Deployment topology, eviction and
persistence policies are not verified here.

Guest chat is off unless MCP_GUEST_OLLAMA_MODEL selects one exact
ollama/<model-id> already pinned to the public hub's loopback Ollama. It is
limited to 4,000 input characters, 256 output tokens and a 25-second caller
deadline; there is no cloud, automatic search, or tool execution fallback.
Search allows 3–10 results without AI synthesis. Crawl queues one page through
the existing public-network checks; guests cannot query the global job lookup.
