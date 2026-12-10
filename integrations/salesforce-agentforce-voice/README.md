# Salesforce Agentforce Voice for Exotel

Connects an **Exotel** phone number to a **Salesforce Agentforce Voice** agent.

Exotel's Voicebot applet streams the call to this service over WebSocket. The service signs in to
Salesforce, translates the two protocols, moves audio both ways and tells the Exotel flow how the call
ended (agent finished, or hand the caller to a human). Neither Exotel nor Salesforce needs any change.

```
Caller ─PSTN─► Exotel flow ─► Voicebot applet ─wss─► AFV Serializer ─wss + RS256 JWT─► Salesforce Agentforce Voice
                    ▲                                     │
                    └── Passthru /passthru?CallSid= ◄─────┘   200 = agent escalated → Connect   302 → Hangup
```

Verified end to end on a live Exotel number and a live Salesforce org (December 2026): greeting, multi-turn
conversation, barge-in, human handoff with context headers, and caller hangup at 24 kHz PCM16 and 8 kHz µ-law.

## Start here

How every event and message body is handled, with measured latency: [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

**Full setup guide (Exotel account and KYC → Salesforce → bridge → call flow → test):
[`docs/GUIDE.md`](docs/GUIDE.md).** No coding needed.

## Quick start

```sh
git clone https://github.com/exotel/Agent-Stream.git
cd Agent-Stream/integrations/salesforce-agentforce-voice
./quickstart.sh
```

`quickstart.sh` installs dependencies, creates the signing key, asks for your Salesforce My Domain, Org ID,
Exotel number and account SID, starts the bridge and a free HTTPS tunnel (`cloudflared`), and prints the
certificate for Salesforce and the exact URLs for the Exotel flow. Use your own HTTPS host with
`PUBLIC_URL=https://voice.yourcompany.com ./quickstart.sh`. Stop with `./quickstart.sh stop`.

Manual setup instead:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
mkdir -p keys && openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 \
  -keyout keys/afv.key -out keys/afv.crt -subj "/CN=exotel-afv" && chmod 600 keys/afv.key
cp .env.example .env && chmod 600 .env     # fill in AFV_URL, AFV_ORG_ID, AFV_TO_ADDRESS, ADMIN_TOKEN, ...
.venv/bin/python afv_serializer.py
```

Or with Docker: `docker build -t afv-serializer . && docker run --env-file .env -v $PWD/keys:/app/keys:ro -p 8080:8080 afv-serializer`.

Exotel flow (App Bazaar):

1. **Voicebot** applet: `wss://<your-host>/<exotel_account_sid>/exotel?sample-rate=24000`
2. **Passthru** applet: `https://<your-host>/passthru` → **200**: Connect applet (human queue); **302**: Hangup.

Call the number. The agent greets you after Salesforce sets up the session (about 4–5 s today).

## Configuration (`.env`)

| Setting | Value |
|---|---|
| `AFV_URL` | `wss://<MyDomain>.my.salesforce-scrt.com/voice-bot/ws/v1/session` (note `salesforce-scrt.com`) |
| `AFV_ORG_ID` | 15-character Org ID (the 18-character form is rejected) |
| `AFV_SUB` | Empty for an External Voice channel. Service Cloud Voice Contact Center setups: the Call Center API name |
| `AFV_TO_ADDRESS` | Exactly the channel's Messaging Platform Key, e.g. `+918012345678` (used to find your certificate) |
| `AFV_CLIENT_ID` | Partner id agreed with Salesforce (e.g. `exotel`) |
| `AFV_PRIVATE_KEY_PATH` | `keys/afv.key` |
| `AFV_ENCODING` | `auto` (default): audio format per call from the Voicebot URL's `?sample-rate=` |
| `ALLOWED_EXOTEL_ACCOUNT_SIDS` | Your Exotel account SID(s). Strongly recommended: other accounts are refused before Salesforce is contacted |
| `ADMIN_TOKEN` | Long random string; protects `/metrics`, `/calls`, `/outcome`, `/dashboard` |
| `AFV_INITIATE_TIMEOUT_SECONDS` / `AFV_SETUP_DEADLINE_SECONDS` | `10` / `15` (Salesforce session setup takes 3–5 s) |

All other settings and defaults are in `.env.example`. Keep the host clock on NTP: Salesforce allows no clock skew.

### Audio

| Voicebot URL | Sent to Salesforce | Notes |
|---|---|---|
| `?sample-rate=24000` | `pcm16`, `"24000"` | Recommended. Bytes pass through unchanged |
| `?sample-rate=8000` | `audio/x-mulaw`, `"8000"` | The serializer converts PCM ↔ µ-law |
| `?sample-rate=16000` | `pcm16`, `"16000"` | Relayed as-is (no resampling). **Salesforce currently rejects it** (`REASON_INVALID_REQUEST`); use 24000 or 8000 |

### What the serializer sends to Salesforce

Handshake headers: `Authorization: Bearer <RS256 JWT>` (`iss` = Org ID, `iat` = now − 5 s, `exp` = now + 180 s,
`jti`; `sub` only for Contact Center setups), `To-Address` (from `AFV_TO_ADDRESS`), `From-Address` (caller in
E.164), `Client-Id`, and `x-client-trace-id` (random per connection; logged, give it to Salesforce when tracing).
Then `initiate` → `initiate_response` → `connected` → `start` → media, per the Agentforce Voice Streaming API guide.

## Human handoff with context

When the agent escalates, Salesforce sends `disconnect HANDOFF`; the serializer closes the Voicebot socket and
Passthru returns 200. Point the **Connect** applet on that branch at a **Dynamic URL**:
`https://<your-host>/connect`, and set `HANDOFF_TRUNK_SID` (or `HANDOFF_NUMBERS`), or name the trunk in the URL:
`https://<your-host>/connect?trunk=<trunk_sid>` (overrides the setting; `sip:` prefix optional). The reply tells Exotel where
to dial and, for a SIP trunk, carries the Agentforce context as SIP headers your contact centre can read:

```json
{"fetch_after_attempt": false, "destination": {"trunk": "<HANDOFF_TRUNK_SID>"},
 "record": true, "recording_channels": "dual", "max_ringing_duration": 45,
 "custom_params": "X-AFV-CallSid=<Exotel CallSid>&X-AFV-Session=<voiceSessionId>&X-AFV-VoiceCallId=<Salesforce VoiceCall id>&X-AFV-Status=HANDOFF&X-AFV-Reason=REASON_CALL_ESCALATED&X-AFV-TraceId=<trace>&X-AFV-Ctx-<key>=<callContextData value>"}
```

Header names start with `HANDOFF_HEADER_PREFIX` (default `X-AFV-`, the usual form for custom SIP headers and what Exotel's docs show). Set it to `AFV-` or empty if your contact centre expects other names. Values are URL-encoded and Exotel's limits are enforced (10 headers, 800 bytes each, 4 KB total; names never
start with `Exotel-`/`Veeno-`). `X-AFV-VoiceCallId` opens the Salesforce VoiceCall (with the agent's
conversation) for the human. Anything the agent stores in `callContextData` arrives as `X-AFV-Ctx-*`.

To send the same context anywhere else (CRM, ticketing, data lake), set `OUTCOME_WEBHOOK_URL`: every finished
call is POSTed there as JSON (outcome, reason, voiceSessionId, VoiceCall id, callContextData, latencies, timeline),
with `Authorization: Bearer <OUTCOME_WEBHOOK_TOKEN>` if set. `GET /outcome?CallSid=` returns it on demand.

## SIP alternative

If you connect Exotel to Salesforce over a SIP trunk instead, point the **Connect** applet's Dynamic URL at
`https://<your-host>/sip-connect` and set `SIP_TRUNK_SID`. It returns the trunk plus a fresh hex-encoded
`User-to-User` header (`{orgId, scrt2Domain, token}`) per call. Check in your SBC trace that the full header
arrives (Exotel's custom-header limit is documented as 800 bytes; the UUI is about 1,100).

## Endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `wss://…/exotel`, `wss://…/<account_sid>/exotel` | none (account allow-list) | Exotel Voicebot applet |
| `GET /passthru?CallSid=` | none | Exotel Passthru applet: 200 if the agent escalated or the bot failed (`BOT_FAILURE_ACTION=human`), else 302 |
| `GET /connect` | none | Exotel Connect Dynamic URL for the human handoff (trunk/numbers + context headers) |
| `GET /sip-connect` | none | Exotel Connect Dynamic URL (SIP path) |
| `GET /health`, `GET /ready` | none | Liveness; readiness (503 while draining or full: use for the load balancer) |
| `GET /outcome?CallSid=`, `/calls`, `/metrics`, `/dashboard?token=` | `ADMIN_TOKEN` | Per-call result, live calls, Prometheus metrics, dashboard |

## Troubleshooting

Every call writes one line to `logs/calls.jsonl` with the outcome, `statusReason`, Exotel CallSid,
Salesforce `voiceSessionId`, `traceId`, latencies and a timeline.

| Outcome / log | Cause | Fix |
|---|---|---|
| `AFV_HANDSHAKE_HTTP_404` | Partner WebSocket not enabled for the org, or wrong URL | Ask Salesforce to enable it; check `salesforce-scrt.com` |
| `AFV_HANDSHAKE_HTTP_401` | Certificate not on the channel (or not yet cached: wait 15 min), key mismatch, 18-char Org ID, `sub` set for a non-Contact-Center channel, `AFV_TO_ADDRESS` ≠ Messaging Platform Key, clock skew | Re-check config; do not retry in a loop |
| `REASON_INVALID_REQUEST` | Unsupported audio format (16 kHz), or a Salesforce-side issue | Use 24000 or 8000; if it persists, send Salesforce the `voiceSessionId` |
| `REASON_CHANNEL_NOT_FOUND` | No channel for `AFV_TO_ADDRESS` | Match the Messaging Platform Key exactly |
| `AFV_NO_INITIATE_RESPONSE` | Salesforce took longer than `AFV_INITIATE_TIMEOUT_SECONDS` | Raise it (10 s); ask Salesforce about setup time |
| `AUDIO_FORMAT_MISMATCH` | Rate other than 8000/16000/24000 | Fix `?sample-rate=` |
| `EXOTEL_ACCOUNT_MISMATCH` / `_NOT_ALLOWED` | Call from an account not in the URL / allow-list | Fix the Voicebot URL or `ALLOWED_EXOTEL_ACCOUNT_SIDS` |
| Caller hears ~5 s of silence first | Salesforce session setup (`latencyMs.setup`) | Expected today; raise with Salesforce |
| Escalation hangs up | Passthru branches swapped | 200 → Connect, 302 → Hangup |

Integrators building their own Exotel bot: every field you send Exotel must be a JSON **string**
(`sequence_number`, `media.chunk`, `media.timestamp`). Exotel ends the stream on a number
(`Stream[DisconnectedBy]=bot`). Agent audio chunks must be multiples of 320 bytes, 3.2–100 KB.

## Testing

```sh
./run_local_test.sh     # unit tests + fake Salesforce + simulated Exotel calls at 24/16/8 kHz
```

No phone or Salesforce needed. Covers hangup, handoff, agent end, barge-in, malformed frames, idle socket,
early DTMF, account checks, admin auth, `/sip-connect`, graceful shutdown, and Exotel's string-only wire types.
`exotel_sim.py` can also drive a real Salesforce org through a running serializer (no phone).

## Operations

- **Scale**: one process ≈ one CPU core; 100 concurrent 24 kHz calls measured at ~1 ms event-loop lag and
  ~56 MB RSS. Run several behind a load balancer (WebSocket pass-through, health check `/ready`) and set
  `OUTCOME_REDIS_URL` so `/passthru` works on any instance.
- **Deploys**: SIGTERM → `/ready` 503, live calls finish (`SHUTDOWN_GRACE_SECONDS`), then exit.
- **Monitoring**: `prometheus-alerts.yml` (handshake failures by code, error rate, setup latency, capacity,
  event-loop lag). Logs are JSON with `LOG_FORMAT=json`; caller numbers are masked by default.
- **Limits**: sessions cannot be resumed; if either socket drops the call ends. Salesforce ends calls at 115 min.

## Security

- The Voicebot URL carries no credentials; restrict callers with `ALLOWED_EXOTEL_ACCOUNT_SIDS` and serve
  only over TLS (`wss://`, `https://`).
- The private key and `.env` never leave the host and are git-ignored. Rotate the key yearly: register the
  new certificate on the channel first, wait 15 minutes, then switch `AFV_PRIVATE_KEY_PATH`.
- A fresh short-lived JWT is minted per connection. Peer-supplied ids are sanitised before logs, file paths
  or Redis keys. See [`SECURITY.md`](SECURITY.md) for scan results and how to report issues.

## Files

`afv_serializer.py` bridge and HTTP endpoints · `codec.py` audio · `observability.py` logs, metrics,
dashboard · `outcome_store.py` memory/Redis outcomes · `quickstart.sh` one-command setup · `mock_afv.py` fake Salesforce · `exotel_sim.py`
fake Exotel call · `run_local_test.sh`, `test_units.py` tests · `prometheus-alerts.yml` alerts.
