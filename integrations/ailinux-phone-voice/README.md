# TriForce Nova phone pilot

Inbound-only Easybell SIP pilot, separate from Discord voice history and tools.
Asterisk 22 AudioSocket sends signed little-endian 8 kHz mono PCM (20 ms frames)
and DTMF to a loopback-only Python service. Existing PJSIP registration and auth
objects must already be configured locally; the included config contains no SIP
credentials. TLS and mandatory SDES-SRTP are required. No outbound dialplan.

## Layout

- `bridge.py`: bounded one-call AudioSocket server, 8-digit PIN + #, 5 failed
  PIN attempts per 10 minutes, up to 10 voice turns and 8 minutes per call.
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

## Test and operational checks

`python -m unittest -v test_bridge` uses mocked providers and checks malformed
frames, busy rejection, PIN rejection, lockout and an authenticated audio turn.
`smoke_live.py` requires an already running local service and local access to the
PIN; sends only synthetic speech (arithmetic question), calls configured providers,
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
