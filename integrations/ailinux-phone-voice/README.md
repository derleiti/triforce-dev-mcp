# TriForce Nova phone pilot

Inbound-only Easybell SIP pilot, separate from Discord voice history and tools.
Asterisk 22 AudioSocket sends signed little-endian 8 kHz mono PCM (20 ms frames)
and DTMF to a loopback-only Python service. Existing PJSIP registration and auth
objects must already be configured locally; the included config contains no SIP
credentials. TLS and mandatory SDES-SRTP are required. No outbound dialplan.

## Layout

- `bridge.py`: bounded one-call AudioSocket server, optional 8-digit PIN + #
  (default required), 5 failed PIN attempts per 10 minutes in PIN mode, or
  20 public sessions per rolling hour (per process) in explicitly enabled public
  mode. Both modes allow up to 10 voice turns and 8 minutes per call.
- `chat.py`: existing TriForce provider routing, German telephone prompt,
  in-memory session history only, no MCP tools or Discord history.
- `generate_prompts.py`: pre-generates fixed non-sensitive neural TTS prompts.
- `requirements.lock`: separate speech runtime dependency versions.
- `triforce-phone-voice.service`: master-specific systemd pilot unit; read-only
  home/system, private temporary state and loopback port 9019.
- `pjsip-phone.conf`, `extensions-phone.conf`, `rtp-phone.conf`: credential-free
  Asterisk pilot configuration, including registration line matching and inbound
  dialplan. The existing registration/auth configuration must remain local.

The pilot is deployed on `ailinux`. The eight-digit PIN is generated locally,
owned by the service user, mode 0600, in `/var/lib/triforce-phone/pin` (not Git).
The caller enters that PIN followed by # on the telephone keypad. Never paste the
PIN or SIP passwords into logs/chat. Audio recognition is local; transcribed text
is sent to the configured Groq model, and generated replies to the configured
Edge TTS service. Asterisk/provider call metadata may still be retained. No
recording or persistent transcription history is implemented by this bridge.

## Public telephone mode

For a deliberately public, tool-free telephone pilot, set
`Environment=TRIFORCE_PHONE_REQUIRE_PIN=0` in a dedicated systemd service
drop-in. Pre-generate the fixed `public.pcm` greeting before enabling this
mode. Callers hear an AI greeting and can speak without keypad entry. Do not
expose AudioSocket beyond loopback. SIP authentication and TLS/SRTP remain
unchanged. Anyone able to reach the number can converse with the restricted
agent and consume provider resources within its limits; do not attach private
history, data or administrative tools. To revert, set the value to `1` (or
remove the drop-in) and restart the phone service when no call is active.

## Test and operational checks

`python -m unittest -v test_bridge` uses mocked providers and checks malformed
frames, busy rejection, PIN rejection, lockout, authenticated and public audio
turns, public call limits and the safe default mode.
`smoke_live.py` requires an already running local service and local access to the
PIN in the default mode, or `--public` for public mode; sends only synthetic
speech (arithmetic question), calls configured providers,
and asserts the spoken answer by offline STT. It never dials a telephone number.
Run it manually, not as ordinary CI. The deployed service passed both test types.
The internal Asterisk Local channel test established the AudioSocket connection
and ended with zero active channels. Real incoming provider call and keypad
DTMF/SRTP media are still pending an end-to-end user test. Firewall remains
unchanged; no public RTP/SIP firewall openings were added.

## Rollback

Stop/disable `triforce-phone-voice.service`, stop Asterisk, and restore the local
Asterisk configuration backup created before installing the phone include. Start
Asterisk again to return to registration-only operation. Do not copy the backup
or live PIN/config into Git. Restore only after checking no calls are active.
Do not restart TriForce for changes to this independent service. No changes were
made to the private Zombie SIP account or other federation nodes.

## Owner-number support and optional OpenAI Live

Asterisk trusts provider-supplied caller identification for display and routing,
not authentication. The local `nova-phone-owner.conf` includes the explicit
owner-number variants in the globals section. Unknown, hidden or unmatched
numbers use the public 9019 bridge. Matched numbers use loopback port 9020;
caller ID alone grants no private privileges. Both routes are limited to one
simultaneous call via Asterisk. The owner bridge forwards to the existing
Whisper/Groq/TTS bridge by default. It preserves the Asterisk-generated UUID
as trusted local call metadata; spoken text is never used for authorization.

During a matched call, run `python phone_admin.py status` in the authenticated
server SSH session, verify that it is your own current call, then run
`python phone_admin.py approve <challenge>`. Only that call receives fixed
read-only diagnostics (allowlisted service states, disk usage and load), for at
most five minutes. `python phone_admin.py revoke` revokes the grant. Grants
expire and are removed when the call ends, with no admin shell, arbitrary MCP
execution, credentials, data access or write operations. Public support is
limited to general project information and an HTTP health check. The model
never sees the approval challenge or phone number.

The optional `triforce-phone-live.service` uses the existing TriForce OpenAI key
through the canonical settings loader and the official GPT-Live primary
WebSocket. It sends a spoken AI/provider disclosure before caller audio, and
handles only the fixed diagnostic delegation. Live is disabled by default:
`TRIFORCE_PHONE_LIVE_ENABLED=0`. After the operator has verified API credit and
consented to cost, enable it explicitly in a service drop-in. A persistent
budget permits at most three 300-second Live attempts per rolling 24 hours;
when disabled, unavailable at startup or budget-exhausted, the original
scoped voice backend remains available. No caller audio, transcripts or
credentials are retained by this implementation. Live sends audio to OpenAI;
fallback sends transcribed text to Groq and reply text to the existing TTS.

Tests: run `test_live_voice` with the core TriForce Python and `test_bridge`
with the dedicated speech venv. The new service and dialplan may be rolled
back independently; do not merge secrets or local owner number configuration
into the repository. The public bridge must remain enabled for fallback.

## Private Sign in with ChatGPT provider (preview)

This optional integration uses the official OSS Sign in with ChatGPT (SIWC)
OAuth registration and public Responses API. It is not a ChatGPT web session,
not a connection to an existing ChatGPT conversation or memory, and not an
API-credit bypass. Account/plan/workspace eligibility and the user-approved
usage limits still apply. The connected personal account is never used for
public callers or for a number match without a valid local approval. Do not
turn this owner-only deployment into a remotely hosted subscription-sharing
service for other users without appropriate OpenAI approval.

The `siwc-mode.conf` service drop-in enables the optional provider and creates
an owner-only `/var/lib/triforce-phone-siwc` state directory. No account is
connected by installation. Stable host ID, account profiles, model choice,
access/refresh tokens and expiry are separate from the repository. OAuth
credentials use owner-only files with atomic writes and a serialized refresh
lock. The authorization flow uses fresh PKCE S256, state, nonce and validated
RS256 ID tokens against the official issuer JWKS. No ChatGPT password, browser
cookies, private backend endpoints or API key are used. Select only models
returned by the signed-in account; prefer the eligible GPT-6.2 slug. Each
request sends only the bounded current call's text and permitted context using
`store=false` and `stream=true`, and must reach `response.completed`. No
persistent conversation transcripts are added. Account errors never trigger
paid OpenAI API-key requests. If no account is connected, the original Groq
provider remains available. If a connected ChatGPT request fails, its private
turn is not retried on another provider. Edge TTS still receives reply text.

### Connect your own account

Use a trusted SSH session from the desktop to the self-hosted master, with a
loopback-only SSH port forward so the desktop browser can reach the same local
callback listener without exposing any public HTTP port:

```sh
ssh -t -L 127.0.0.1:1455:127.0.0.1:1455 -o ExitOnForwardFailure=yes ailinux 'cd ~/workspace/triforce/integrations/ailinux-phone-voice && ../../.venv/bin/python siwc_account.py login --no-browser'
```

Open the printed official OpenAI authorization URL in your desktop browser.
Choose your own eligible account/workspace and explicitly approve ChatGPT plan
usage. Never paste the callback URL, authorization code, tokens, cookies or
password into support chats. The TLS-protected token exchange occurs on the
master, and the callback is only accessible over loopback/SSH. This SSH tunnel
is the deployment's chosen loopback transport; the official self-hosted VM
guide also documents local sign-in and secure transfer of protected credentials.

After sign-in, use the core runtime from the integration directory:

```sh
../../.venv/bin/python siwc_account.py status
../../.venv/bin/python siwc_account.py models
../../.venv/bin/python siwc_account.py model ELIGIBLE_MODEL_SLUG
../../.venv/bin/python siwc_account.py test
```

The last command sends one synthetic text request using the selected account's
plan. Review and manage app access, plan limits and optional credit usage at
https://chatgpt.com/settings/usage. `accounts` lists separate registrations,
`select PROFILE_ID` selects an existing one, `login --profile PROFILE_ID`
reauthorizes it, and `login --new` starts a different registration. Ordinary
`login` reuses the active registration, if present. `logout` attempts remote
refresh-token revocation and removes local tokens even if revocation cannot be
confirmed. If necessary, disconnect the app in ChatGPT settings. For phone use,
call from the configured owner number and use the existing `phone_admin.py`
local confirmation for that call. The private account is not unlocked merely
by caller ID. The spoken response identifies a switch to the ChatGPT provider.

Roll back only the SIWC provider by removing its dedicated service drop-in and
restarting `triforce-phone-voice` when idle; revoke the account separately if
it was connected. Do not copy credential records into Git or ordinary source
backups. Run `../../.venv/bin/python -m unittest -v test_siwc_account` for the
mocked protocol, storage, signature, refresh, SSE and owner-gate tests. Real
account authorization and live ChatGPT inference require the owner's consent.

Official documentation:
- https://developers.openai.com/siwc/token-sharing-open-source/sign-in
- https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions
- https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference
- https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
- https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms

## Private owner-number NVIDIA Nemotron route

The optional `nim-mode.conf` drop-in selects hosted Nemotron 3 Ultra 550B-A55B
for the existing private owner-number route (9020 -> 9019). No SIP or global
TriForce provider configuration is changed. Public calls continue using
GPT-OSS-20B. The caller-number match is only a routing hint, never permission
for admin operations or private data. Only the independent per-call local
grant enables the existing allowlisted read-only diagnostics. The NVIDIA
Build free endpoint label does not guarantee production/commercial use or
permanent free access; this configuration is limited to private testing.
No public NIM entitlement is enabled.

The phone adapter reuses `app.services.provider_chat.chat_completion` in its
existing compact JSON mode, which disables thinking, avoids sampling/tool
retries and uses the canonical provider settings. It validates the official
hosted endpoint and the allowlisted model IDs, requires a complete response
with exactly one spoken `answer` string and never executes model tool calls.
Ultra has a 9-second request deadline, Lightning a 5-second fallback deadline.
An ordinary conversation can fall back to GPT-OSS-20B; private diagnostic
turns fail locally instead of forwarding diagnostic data to a different
provider. Auth/payment/rate-limit failures do not retry another NIM model.
The state directory `/var/lib/triforce-phone-nim` stores only a locked,
owner-only rolling limit of 60 NIM request attempts per 24 hours, across
restarts. The existing per-call and public limits remain in place. The
first spoken answer identifies the NIM model; transcripts remain in bounded
call memory. Transcribed text is sent to NVIDIA, reply text to the existing
TTS. No credentials or conversation contents are logged by this adapter.

NIM takes precedence for new owner calls when enabled. The optional official
ChatGPT-account integration remains available when this drop-in is disabled;
existing ChatGPT conversation turns are never switched to NIM. Removing the
NIM drop-in (or setting `TRIFORCE_PHONE_NIM_ENABLED=0`) and restarting only
`triforce-phone-voice` when idle restores the prior selection. No changes to
shared model discovery or its stale cached status are required for this fixed
private route. Use the core Python to run `test_phone_nim`, including the
negative authorization, budget, response, timeout and fallback tests. A
synthetic local AudioSocket integration test can verify the exact provider
from sanitized `telephone answer provider` log entries. For a real private
call the registered owner number must be presented to Asterisk; unmatched
or hidden numbers are intentionally routed to the public provider.

## Inbound caller-ID correction and resilient speech fallback

On the shared inbound endpoint do not set a fixed `callerid=Nova <...>`:
when PAI/RPID are missing, Asterisk otherwise uses that configured identity
instead of the SIP From number. Retain `trust_id_inbound=yes` for provider
identity handling. This does not authenticate the caller; private diagnostics
still require the independent local per-call confirmation. Outbound calls
must set the correct caller ID separately. Verify real inbound identity after
reloading the endpoint; no change to the SIP registration, TLS or RTP settings.

The phone-specific Groq fallback uses the documented GPT-OSS low reasoning
mode, `include_reasoning=false`, a bounded 512 completion-token budget, and
requires a complete final text response. One bounded retry is allowed for
transient network/5xx errors, never for auth/payment/rate-limit failures.
A provider error produces a short local retry message rather than terminating
an otherwise working call. Logs contain only fixed categories/HTTP status,
never response bodies, speech transcripts or credentials. The NIM owner route
and public model restrictions are unchanged.
