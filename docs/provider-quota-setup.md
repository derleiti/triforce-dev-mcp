# Optional chat providers and probe budgets

Use the server environment only. Never put keys in a client, Git or a support ticket.
The following portals issue keys. Signing up does not establish zero-cost inference.

| Provider | Environment variable | Account |
| --- | --- | --- |
| Z.ai | ZAI_API_KEY | https://z.ai/manage-apikey/apikey-list |
| SambaNova | SAMBANOVA_API_KEY | https://cloud.sambanova.ai/apis |
| DeepInfra | DEEPINFRA_API_KEY | https://deepinfra.com/dash/keys |
| Novita | NOVITA_API_KEY | https://novita.ai/settings/key-management |
| Cohere | COHERE_API_KEY | https://dashboard.cohere.com/api-keys |
| Together | TOGETHER_API_KEY | https://api.together.ai/settings/api-keys |
| Fireworks | FIREWORKS_API_KEY | https://app.fireworks.ai/settings/users/api-keys |

Adding a key enables catalog discovery. Check the existing CAPABILITY_AVAILABLE_PROVIDERS
list before adding keys. Providers already listed can start spending on the next cycle.
For zero-cost checks, use free mode and explicitly confirm only individually reviewed
model IDs via CAPABILITY_FREE_PROBE_CONFIRMED and CAPABILITY_FREE_PROBE_MODEL_IDS.
The latter also affects client eligibility. Review redistribution rights and account
billing first. Never assume a trial, signup credit or a provider label covers public traffic.
Avoid full mode. The chat adapter can also be called directly by authorized clients.

The refresh log separates scheduled, probed, timed_out, budget_skipped and cooldown_skipped.
Budget counters track HTTP attempts per UTC day. A model can require multiple attempts.
The 300 second timeout applies to the probe batch. Completed checks are retained.
The timeout does not cover catalog discovery. Remove newly added credentials and
restore the previous environment and code revision to roll back after a release.
