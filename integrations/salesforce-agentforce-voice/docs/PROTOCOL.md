# How the bridge handles a call: events, message bodies and latency

This is the wire-level reference: every message the bridge receives and sends on each side, in order, with
the body it carries. Values are examples. Exotel's side uses `snake_case` and **string values only**;
Salesforce's side uses `camelCase`. The bridge always rebuilds messages; it never forwards one side's JSON to
the other.

```text
Exotel Voicebot applet  ◄──wss──►  Bridge  ◄──wss + RS256 JWT──►  Salesforce Agentforce Voice
     (PCM16, 24/8 kHz)                        (pcm16 24 kHz or µ-law 8 kHz)
```

## 1. Call start

### 1.1 Exotel → bridge: `connected`, then `start`

Exotel opens `wss://<host>/<account_sid>/exotel?sample-rate=24000` (no credentials), then sends:

```json
{"event": "connected"}
```

```json
{"event": "start", "sequence_number": "1", "stream_sid": "5bc5fb21bb40b4af056bac6c90531ac9",
 "start": {"stream_sid": "5bc5fb21bb40b4af056bac6c90531ac9", "call_sid": "593d4d40fca379c6559bf1fdff0d1ac9",
           "account_sid": "yourcompany1", "from": "09876543210", "to": "08012345678",
           "custom_parameters": {},
           "media_format": {"encoding": "base64", "sample_rate": "24000"}}}
```

The bridge checks the account (URL and `ALLOWED_EXOTEL_ACCOUNT_SIDS`), picks the audio format from
`sample_rate` (24000 → pcm16, 8000 → µ-law), and immediately opens Salesforce. Caller audio that arrives
meanwhile is buffered (up to `CALLER_PREBUFFER_SECONDS`) and replayed in order.

### 1.2 Bridge → Salesforce: WebSocket upgrade

```http
GET /voice-bot/ws/v1/session HTTP/1.1
Host: <MyDomain>.my.salesforce-scrt.com
Authorization: Bearer <RS256 JWT>
To-Address: +918012345678
From-Address: +919876543210
Client-Id: exotel
x-client-trace-id: 9ac19d0d-0885-42ca-9737-a717cc0e7a87
```

JWT claims: `{"iss": "<15-char Org ID>", "iat": <now-5>, "exp": <now+180>, "jti": "<uuid>"}` (plus `sub` only for
a Service Cloud Voice contact center). A fresh JWT and trace id are made for every connection.
Salesforce answers `101 Switching Protocols`, or `401` (auth / certificate / channel) / `404` (feature or URL).

### 1.3 Bridge → Salesforce: `initiate`, sent the instant the socket opens

```json
{"event": "initiate", "mediaFormat": {"encoding": "pcm16", "sampleRate": "24000"},
 "callId": "593d4d40fca379c6559bf1fdff0d1ac9",
 "callContextData": {"exotelCallSid": "593d4d40fca379c6559bf1fdff0d1ac9",
                     "exotelStreamSid": "5bc5fb21bb40b4af056bac6c90531ac9"}}
```

`callContextData` also carries Exotel's `custom_parameters` (key ≤ 64, value ≤ 256 characters).

### 1.4 Salesforce → bridge: `initiate_response`

```json
{"event": "initiate_response", "clientCallId": "593d4d40fca379c6559bf1fdff0d1ac9",
 "voiceSessionId": "78aa6bac-57e1-4687-8776-413eaeb58bb3",
 "status": "Success", "statusReason": "REASON_SESSION_INITIATED"}
```

On `Failure` (`REASON_INVALID_REQUEST`, `REASON_CHANNEL_NOT_FOUND`, …) the bridge records the reason, closes
both sockets and Passthru sends the caller to a human (200, `BOT_FAILURE_ACTION=human`, default) or hangs up (302). No answer within `AFV_INITIATE_TIMEOUT_SECONDS` → `AFV_NO_INITIATE_RESPONSE`.

### 1.5 Bridge → Salesforce: `connected`, `start`

```json
{"event": "connected"}
```

```json
{"event": "start", "start": {"streamSid": "5bc5fb21bb40b4af056bac6c90531ac9",
                             "mediaFormat": {"encoding": "pcm16", "sampleRate": "24000"}}}
```

Then the buffered caller audio and DTMF are replayed and the call is live.

## 2. During the call

### 2.1 Caller audio: Exotel → bridge → Salesforce

```json
{"event": "media", "sequence_number": "57", "stream_sid": "5bc5…",
 "media": {"chunk": "55", "timestamp": "1100", "payload": "<base64 PCM16 LE mono, ~20 ms>"}}
```

becomes

```json
{"event": "media", "sequenceNumber": "57", "media": {"payload": "<base64 audio>"}}
```

24 kHz bytes are passed through unchanged; at 8 kHz they are converted to µ-law. One Exotel frame → one
Salesforce frame, sent at once.

### 2.2 Agent audio: Salesforce → bridge → Exotel

```json
{"event": "media", "sequenceNumber": null,
 "media": {"turnId": "01a259b8-8a78-742d-b509-ee1f051b7181", "track": "inbound", "payload": "<base64, ~0.3–0.6 s>"}}
```

becomes one or more

```json
{"event": "media", "sequence_number": "58", "stream_sid": "5bc5…",
 "media": {"chunk": "12", "timestamp": "4300", "payload": "<base64 PCM16, 100 ms pieces>"}}
```

Exotel rules the bridge enforces: every piece is a multiple of 320 bytes, at least 3,200 bytes, at most
100 KB; **all fields are strings** (Exotel ends the stream if a number is sent). A whole Salesforce frame is
forwarded immediately; only a tail under 3,200 bytes waits `EXOTEL_TAIL_FLUSH_MS` (50 ms) and is padded.
A new `turnId` is recorded as an agent turn in the call timeline.

### 2.3 Barge-in: Salesforce `clear`

```json
{"event": "clear", "streamSid": "5bc5…"}
```

The bridge drops its own unplayed audio, sends Exotel

```json
{"event": "clear", "stream_sid": "5bc5…"}
```

and returns any outstanding marks to Salesforce (so it knows those words were cut off).

### 2.4 Playback checkpoints: `mark` (both ways)

Salesforce → bridge `{"event": "mark", "mark": {"name": "seg-3"}}` → bridge sends its buffered audio, then
Exotel `{"event": "mark", "sequence_number": "61", "stream_sid": "5bc5…", "mark": {"name": "seg-3"}}`.
When Exotel has played up to it, Exotel → bridge `{"event": "mark", "stream_sid": "5bc5…", "mark": {"name": "seg-3"}}`
→ Salesforce `{"event": "mark", "sequenceNumber": "62", "streamSid": "5bc5…", "mark": {"name": "seg-3"}}`.

### 2.5 Keypad: Exotel `dtmf`

```json
{"event": "dtmf", "sequence_number": "70", "stream_sid": "5bc5…", "dtmf": {"digit": "5", "duration": "120"}}
```

becomes

```json
{"event": "dtmf", "sequenceNumber": "63", "dtmf": {"digit": "5", "duration": 120}}
```

## 3. Call end

| Who ends it | Message in | Bridge does | Exotel flow continues with |
|---|---|---|---|
| Caller hangs up | Exotel `{"event": "stop", "stop": {"reason": "callended"}}` | Salesforce `{"event": "stop"}`, close both | Passthru → **302** → Hangup |
| Agent finishes | Salesforce `disconnect` `ENDED` | Lets the last words play (end mark, ≤ 8 s), closes Exotel socket | Passthru → **302** → Hangup |
| **Agent escalates** | Salesforce `disconnect` `HANDOFF` / `REASON_CALL_ESCALATED` | Same, outcome `handoff` | Passthru → **200** → Connect → `/connect` |
| Bot failure | 401/404/5xx, `initiate` failure or timeout, Salesforce socket drop, Voicebot never reached the bridge | Records `statusReason`, closes both | `BOT_FAILURE_ACTION=human` (default): Passthru → **200** → Connect, headers `X-AFV-Status=BOT_FAILED`, `X-AFV-Reason=<why>`. `hangup`: **302** |
| Rejected call | Wrong or not-allowed Exotel account | Closes the socket | Passthru → **302** always |

Salesforce `disconnect` body:

```json
{"event": "disconnect", "voiceSessionId": "78aa6bac-57e1-4687-8776-413eaeb58bb3",
 "asaVoiceCallId": "0LQxx0000000001", "status": "HANDOFF", "statusReason": "REASON_CALL_ESCALATED",
 "callContextData": {"exotelCallSid": "593d4d40…", "exotelStreamSid": "5bc5…"}}
```

## 4. HTTP calls from Exotel

### 4.1 Passthru: `GET /passthru?CallSid=…` (Exotel adds its call details)

| Outcome | Reply | Body |
|---|---|---|
| Agent escalated (`HANDOFF`) | **200** | `handoff` |
| Agent ended (`ENDED` / `TERMINATED`), caller hung up | **302** | `ended` / `caller_hangup` |
| Bot failure (incl. no record of the call) | **200** if `BOT_FAILURE_ACTION=human` (default), else **302** | `bot_failure` |
| Rejected Exotel account | **302** | `rejected` |

Exotel reads only the status code. The
bridge waits up to `PASSTHRU_WAIT_SECONDS` (2 s) if the call is still closing.

### 4.2 Connect applet Dynamic URL: `GET /connect?CallSid=…[&trunk=<sid>]`

```json
{"fetch_after_attempt": false, "destination": {"trunk": "<HANDOFF_TRUNK_SID>"},
 "record": true, "recording_channels": "dual", "max_ringing_duration": 45,
 "custom_params": "X-AFV-CallSid=593d4d40…&X-AFV-Session=78aa6bac-…&X-AFV-VoiceCallId=0LQxx0000000001&X-AFV-Status=HANDOFF&X-AFV-Reason=REASON_CALL_ESCALATED&X-AFV-TraceId=9ac19d0d-…"}
```

Exotel turns `custom_params` into SIP headers on the INVITE to the trunk, unchanged (verified on a live call):

```text
INVITE sip:<trunk_sid>@tsep.mum1.exotel.com:443 SIP/2.0
X-AFV-CallSid: 593d4d40…
X-AFV-Session: 78aa6bac-…
X-AFV-VoiceCallId: 0LQxx0000000001
X-AFV-Status: HANDOFF
X-AFV-Reason: REASON_CALL_ESCALATED
X-AFV-TraceId: 9ac19d0d-…
X-Exotel-CallSid: 593d4d40…            (added by Exotel)
```

Values are URL-encoded; limits enforced: 10 headers, 800 bytes each, 4 KB total; agent `callContextData`
keys arrive as `X-AFV-Ctx-<key>`. With `HANDOFF_NUMBERS` instead of a trunk, `destination` is
`{"numbers": [...]}` and no headers are sent.

### 4.3 Outcome webhook (optional): `POST <OUTCOME_WEBHOOK_URL>` when every call ends

```json
{"result": "handoff", "status": "HANDOFF", "statusReason": "REASON_CALL_ESCALATED",
 "callSid": "593d4d40…", "accountSid": "yourcompany1", "voiceSessionId": "78aa6bac-…",
 "asaVoiceCallId": "0LQxx0000000001", "traceId": "9ac19d0d-…", "callContextData": {},
 "durationSec": 17.0, "latencyMs": {"afvHandshake": 258, "afvInitiate": 4192, "setup": 4450, "firstAgentAudio": 4669},
 "stats": {"caller_frames": 840, "agent_frames": 6, "clears": 0, "dtmf": 0, "marks": 0, "bad_frames": 0},
 "timeline": ["+238ms exotel_start", "+496ms afv_handshake_ok", "+4688ms afv_initiate_ok", "…"]}
```

Sent with `Authorization: Bearer <OUTCOME_WEBHOOK_TOKEN>` if set; 3 attempts. The same JSON is one line in
`logs/calls.jsonl` and at `GET /outcome?CallSid=` (needs `ADMIN_TOKEN`).

## 5. Measured latency (live call, 9 Dec 2026)

```text
 Exotel                       Bridge                                  Salesforce
 +0      WebSocket connect ──►
 +238    start ─────────────►  ──── TLS + upgrade + JWT ───────────►
 +496                          ◄─── 101 ───────────────────────────── handshake 258 ms
 +496                          ──── initiate (sent < 1 ms later) ──►
                                                                      Salesforce creates the session: 4,192 ms
 +4688                         ◄─── initiate_response Success ──────
 +4688                         ──── connected, start, buffered audio ► (< 1 ms)
 +4907   ◄── greeting ───────  ◄─── first agent media ───────────── 219 ms (text-to-speech)
         caller stops at ≈ +10.65 s
 +11707  ◄── reply ──────────  ◄─── agent media, next turn ───────── reply ≈ 1.06 s
 +13921                        ◄─── disconnect HANDOFF
 +13952  ◄── socket closed (last words played: 31 ms)
 +14.8 s Passthru → 200 (0 ms) ; +15.6 s /connect → trunk + headers (< 25 ms) ; INVITE to trunk
```

| Bridge processing (benchmark, 200 frames each way) | Median | p95 |
|---|---|---|
| Caller audio, Exotel → Salesforce | 0.36 ms | 0.61 ms |
| Agent audio, Salesforce → Exotel (first byte) | 0.59 ms | 0.73 ms |
| Agent audio, end of each sentence | 0.83 ms | 1.00 ms |
| DTMF / barge-in `clear` | 0.28 ms / 0.51 ms | |

The silence before the greeting is ~85% Salesforce session creation (3.9–8.9 s observed). Host the bridge
near Exotel (e.g. AWS Mumbai) to save network time on each hop.
