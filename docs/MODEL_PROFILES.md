# Model role profiles

`GET /v1/client/models` returns the curated HTTP-200 list plus, per model,
a measured role profile under `profile` (with `profile_version` and
`profile_generated_at` also flattened). Backward compatible: old clients
ignore the new fields, a missing profile reads as `not_checked`.

## Contract

```json
{
  "profile_version": 1,
  "profile_generated_at": "2026-12-16T00:00:00Z",
  "profile": {
    "profile_version": 1,
    "profile_generated_at": "2026-12-16T00:00:00Z",
    "roles": {
      "dialogue_fast": {"score": 0.91, "status": "recommended",
                        "latency_ms_p50": 850, "last_verified_at": "...",
                        "failure_class": null},
      "gamemaster_json": {"score": 0.88, "status": "recommended",
                          "schema_valid": true, "last_verified_at": "...",
                          "failure_class": null},
      "companion_decision": {"score": null, "status": "not_checked"},
      "coding_patch": {"score": null, "status": "not_checked"}
    },
    "limits": {"streaming": null, "tools": null, "vision": null,
               "max_output_tokens_tested": null},
    "recommended_params": {
      "dialogue_fast": {"temperature": 0.7, "max_tokens": 220},
      "gamemaster_json": {"temperature": 0.4, "max_tokens": 1800}
    },
    "evidence": [
      {"check": "gamemaster_json_mini_dungeon", "http_status": 200,
       "validator": "pass", "checked_at": "...", "failure_class": null}
    ]
  }
}
```

The profile is nested because `roles` already exists as the capability
role list in `model_details`.

## Status values and thresholds

- `recommended`: score >= 0.80, evidence fresh (7 days)
- `usable`: score >= 0.55, evidence fresh
- `not_recommended`: checked, score < 0.55
- `not_checked`: no evidence yet
- `not_applicable`: role does not apply (e.g. OCR-only model)
- `stale`: evidence older than 7 days

## Checks

Canonical prompt checks with deterministic validators, no LLM judge.
Self-description is a hint, never evidence.

- `dialogue_fast`: short in-character reply, length/format/meta checks,
  latency recorded.
- `gamemaster_json`: 3-room mini dungeon, strict JSON schema, mechanic
  numbers (damage/HP/dice/...) rejected — the game state machine owns
  mechanics.
- `companion_decision`, `coding_patch`: schema prepared, not checked yet.
  OCR stays its own capability check (CopaOCR).

## Failure classes and budget

`quota_exceeded`, `rate_limited`, `auth_failed`, `model_not_found`,
`schema_invalid`, `timeout`, `provider_error`. Temporary failures
(quota/rate-limit/timeout/provider) never overwrite a passed role check
as a capability failure; they only block availability.

Role checks rotate inside the existing hourly probe cycle, only for
already curated models, oldest evidence first, capped by
`CAPABILITY_ROLE_PROBE_LIMIT` per cycle (default 8, 0 disables). Every
role check reserves against the same daily probe budgets
(48/provider/day, 512/day) as availability probes. OpenRouter stays
`:free`-only with `allow_fallbacks=False` and `max_price` 0. Providers
with exhausted credit are blocked for the cycle, including HTTP 400
quota answers.
