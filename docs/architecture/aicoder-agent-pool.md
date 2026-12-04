# AICoder agent pool migration (2026-12-04)

TriForce owns orchestration; managed AICoder invocations force single-agent mode. Native profiles use the source runtime and separate HOME state. Qualified inference models: GPT-5.6 Terra account and NVIDIA Nemotron 3.5 Lightning 30B. Group rounds are advisory, with tools disabled, bounded session history and no automatic restart replay. Group discussion cannot authorize engineering execution. Public support inbox receives fixed acknowledgements; mail cannot authorize implementation. Internal research reports stay separate from the public support inbox.

## Validation

- 86 targeted regression tests passed.
- Live group round: four successful model calls, zero tool calls, persisted session and denied unauthorized assignment; 29.66 seconds total.
- Diff whitespace, selected source compilation and basic credential-pattern scan passed.

## Remaining work before production

- Review and remove unreachable legacy routing branches; qualify role-specific tool permissions, research delivery and support isolation before enabling generated replies.
- Verify standalone session continuity, concurrency, legacy compatibility, provider admission and account availability; qualify Mistral, Google and Ollama separately. Claude remains optional.
- Validate actual scheduler and notifier delivery, group authorization and external access controls, complete integration and CI checks.
- Review existing production changes independently; prepare deployment backup and rollback, merge only after review, then verify runtime health. This branch is not a production deployment.
