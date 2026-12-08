# Connect an Exotel number to a Salesforce Agentforce Voice agent

**Applies to:** Exotel Voicebot applet + Salesforce Agentforce Voice (partner WebSocket).
**Audience:** customer Salesforce and Exotel admins, Exotel support and solutions engineers.
**Time:** about 1–2 hours, plus the time Salesforce takes to enable the feature for your org.

Callers dial your Exotel number. The Exotel call flow streams the call through the **AFV Serializer** to
your Salesforce **Agentforce Voice** agent, which listens and answers. When the agent finishes, the call
hangs up; when the agent escalates, Exotel connects the caller to a human.

```text
Caller -> Exotel number -> Voicebot applet -> AFV Serializer -> Salesforce Agentforce Voice agent
                                 |
                                 +-> Passthru -> Connect (agent escalated) / Hangup (agent finished)
```

Verified end to end on a live Exotel number and Salesforce org (December 2026).

## 1. Licences and access (Salesforce)

Check under Setup → Company Information → **User Licenses** and **Permission Set Licenses**. If an item is
missing, ask your Salesforce account team.

| Need | Where it shows | Why |
|---|---|---|
| Service Cloud (Enterprise/Unlimited) with **Omni-Channel** | User Licenses | Routes the call to the agent |
| **Agentforce** with Agentforce Service Agent | Agentforce Agents page; *Einstein Agent User* licence | The agent and its dedicated agent user |
| **Salesforce Voice User (Partner Telephony)** (Service Cloud Voice with Partner Telephony) | Permission Set Licenses | Voice calls from a partner (Exotel) |
| Permission sets **Contact Center Admin (Partner Telephony)** for the admin, **Contact Center Rep (Partner Telephony)** for human reps | Users → Permission Set Assignments | Set up voice, update VoiceCall records, take escalated calls |
| **Partner WebSocket (Agentforce Voice Streaming API)** enabled for your org | Raise a case with Salesforce | Lets Exotel stream calls into Agentforce Voice |
| Admin with Customize Application, Manage Flows and Agentforce builder access | Your user's profile / permission sets | To do the steps below |

Note your **15-character Org ID** (Setup → Company Information) and your **My Domain**: the first part of
your Setup URL. `https://acme.my.salesforce-setup.com/…` → My Domain is `acme`.

Turn on Voice with Partner Telephony: Setup → Quick Find **Partner Telephony Setup** → enable. You do **not**
need to create a contact center for this integration (skip any prompt to import a contact center XML file).

## 2. Build the Agentforce voice agent

1. Setup → **Agentforce Agents** → **New** → **Agentforce Service Agent** template. Give it a dedicated agent
   user (Einstein Agent User profile).
2. Add the topics and actions the agent needs, and a Data Library if it answers from knowledge.
3. In **Voice Settings**, pick the language and voice.
4. **Commit and Activate** the agent. Routing can only target an active agent.

## 3. Build the call-routing workflow (Omni-Channel flows)

**Inbound routing flow** — Setup → Flows → New → **Omni-Channel Flow** (e.g. `Voice inbound`):

1. New variable `recordId`, type Text, **Available for input** (Salesforce passes the VoiceCall id in it).
2. Add one **Route Work** element:
   - How many work records: **Single**; Record ID Variable: `{!recordId}`
   - Service Channel: the default **Phone** channel (`sfdc_phone`). Don't create your own channel named Phone.
   - Route To: **Agentforce Service Agent** → your agent
   - Fallback Queue: a queue that supports the **VoiceCall** object (required)
3. **Save** and **Activate**.

**Escalation flow** (to hand callers to humans) — another Omni-Channel Flow (e.g. `Voice escalation`) with
Text input variables `recordId` and `disconnectReason`, routing to your human queue. Save and Activate.

**Connect the flows to the agent** — Agentforce Builder → your agent → **Connections → Telephony**:
Inbound Routing = the inbound flow; Escalations = the escalation flow (message e.g. "Transferring you to a
colleague"); Adaptive Response Formats = **Voice Response**.

If your flow does not appear there, Omni-Channel was enabled before the voice licences arrived: turn
Omni-Channel off and on again in Setup → Omni-Channel Settings.

## 4. Create the signing key (serializer host)

```sh
mkdir -p keys
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 \
  -keyout keys/afv.key -out keys/afv.crt -subj "/CN=exotel-afv"
chmod 600 keys/afv.key
```

> **Never share `afv.key`** — not with Salesforce, not in chat, email, tickets or websites such as jwt.io.
> Only `afv.crt` goes to Salesforce. If the key is ever exposed, create a new pair and replace the certificate.

## 5. Create the voice channel (Agentforce Voice Setup)

Open **Setup → Feature Settings → Service → Voice → Agentforce Voice Setup**
(`https://<MyDomain>.my.salesforce-setup.com/lightning/setup/ServiceCloudVoiceAgentforce/home`) → **New Channel**:

| Field | Value | Example |
|---|---|---|
| Channel Name | Any label | `Exotel` |
| Developer Name | API name | `Exotel_wss` |
| Type | **External Voice** | External Voice |
| Messaging Platform Key | Your Exotel number in **E.164** (this becomes the To-Address) | `+918012345678` |
| Public Key | Full contents of `keys/afv.crt`, including the `-----BEGIN CERTIFICATE-----` and `-----END CERTIFICATE-----` lines (a certificate, not a bare public key) | |
| Omni-Channel Routing → Routing Type | **Omni-Flow** | Omni-Flow |
| Omni-Channel Routing → Flow Definition | The inbound flow from step 3 | `Voice inbound` |

Save. Salesforce fills in Messaging Channel ID, Platform Type (Enhanced) and Channel Address Identifier.
The channel is created **inactive**: click **Activate** (top right of the channel page) so it shows **Active**.
**Wait 15 minutes** before the first call: Salesforce caches certificates.

## 6. Configure and start the serializer

```sh
git clone <this repository> afv-serializer && cd afv-serializer
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
```

Edit `.env`:

| Setting | Value |
|---|---|
| `AFV_URL` | `wss://<MyDomain>.my.salesforce-scrt.com/voice-bot/ws/v1/session` (note `salesforce-scrt.com`) |
| `AFV_ORG_ID` | The 15-character Org ID (the 18-character form is rejected) |
| `AFV_SUB` | Leave **empty** (External Voice channel) |
| `AFV_TO_ADDRESS` | Exactly the channel's Messaging Platform Key, e.g. `+918012345678` |
| `AFV_CLIENT_ID` | As agreed with Salesforce, e.g. `exotel` |
| `AFV_PRIVATE_KEY_PATH` | `keys/afv.key` |
| `ALLOWED_EXOTEL_ACCOUNT_SIDS` | Your Exotel account SID |
| `ADMIN_TOKEN` | A long random string (`openssl rand -hex 24`) |

Start it: `.venv/bin/python afv_serializer.py` (or the Docker image, see the README). Expose port 8080 over
HTTPS: a load balancer with a certificate, or for a quick test `cloudflared tunnel --url http://localhost:8080`.
Keep the host clock synchronised (NTP): Salesforce allows no clock skew on the token.

Check: `https://<your-host>/health` returns `{"ok": true, ...}`.

## 7. Build the Exotel call flow

In [my.exotel.com](https://my.exotel.com) → App Bazaar, create a flow and attach it to the ExoPhone:

1. **Voicebot** applet URL: `wss://<your-host>/<exotel_account_sid>/exotel?sample-rate=24000`
   (no credentials in the URL). `?sample-rate=8000` also works; 16000 is not accepted by Salesforce today.
2. Next applet **Passthru**: `https://<your-host>/passthru`
   - **200** (agent escalated) → **Connect** applet to your human queue or number. To pass the conversation
     context to your contact centre, configure this Connect applet with **Dynamic URL**
     `https://<your-host>/connect` and set `HANDOFF_TRUNK_SID` (see "Hand-off context" below).
   - **302** (agent finished, caller hung up, or error) → **Hangup**.

## 8. Test

1. Call the ExoPhone. After about 4–5 seconds (Salesforce session setup) the agent greets you.
2. Have a two- or three-turn conversation.
3. Talk over the agent: it should stop speaking (barge-in).
4. Ask for a human: the call should go to the Connect applet. Ask the agent to end: the call hangs up.
5. Watch calls live at `https://<your-host>/dashboard?token=<ADMIN_TOKEN>`. In Salesforce, check the
   **VoiceCall** and **AgentWork** records for the call.

## Troubleshooting

Find the call: `grep <Exotel CallSid> logs/calls.jsonl`. The line shows `result`, `statusReason`,
Salesforce `voiceSessionId`, `traceId`, latencies and a timeline.

| Symptom | `statusReason` | Cause | Fix |
|---|---|---|---|
| Call drops within 1 s | `AFV_HANDSHAKE_HTTP_404` | Partner WebSocket not enabled, or wrong URL | Ask Salesforce to enable it; check `salesforce-scrt.com` and My Domain |
| Call drops within 1 s | `AFV_HANDSHAKE_HTTP_401` | Certificate missing on the channel or not cached yet; wrong key; 18-character Org ID; `AFV_SUB` set; `AFV_TO_ADDRESS` ≠ Messaging Platform Key; clock skew | Re-check steps 4–6; wait 15 min after a certificate change |
| Call drops after ~4 s | `REASON_INVALID_REQUEST` | 16 kHz audio, or an issue on the Salesforce side | Use `?sample-rate=24000`; otherwise send Salesforce the `voiceSessionId` |
| Call drops after ~4 s | `REASON_CHANNEL_NOT_FOUND` | No active channel for the To-Address | Activate the channel; make `AFV_TO_ADDRESS` exactly the Messaging Platform Key |
| Call drops after ~10 s | `AFV_NO_INITIATE_RESPONSE` | Salesforce session setup too slow | Raise `AFV_INITIATE_TIMEOUT_SECONDS`; ask Salesforce |
| Call drops at once | `EXOTEL_ACCOUNT_NOT_ALLOWED` / `MISMATCH` | Account SID not in the allow-list or URL | Fix `ALLOWED_EXOTEL_ACCOUNT_SIDS` / the Voicebot URL |
| Silence, then the agent | — (`latencyMs.setup` ≈ 4–5 s) | Salesforce session setup | Expected today |
| Silence for the whole call | session up, no agent audio | Agent or flow inactive; Route Work not pointing at the agent; call went to the fallback queue | Activate agent and flow; check Route To = Agentforce Service Agent |
| Escalation hangs up | `result: handoff` | Passthru branches swapped | 200 → Connect, 302 → Hangup |
| Calls stop after a restart | — | Tunnel hostname changed | Update both applet URLs, or use a fixed host |

### What to send when escalating

To **Salesforce**: the `voiceSessionId`, `traceId` (sent as `x-client-trace-id`), time in UTC and the
`statusReason`. To **Exotel**: the CallSid and the Passthru outcome. Never send the private key or `.env`.

## Hand-off context for your human agents

With the Connect applet on Dynamic URL `https://<your-host>/connect` and `HANDOFF_TRUNK_SID` set, the escalated
call reaches your SIP trunk with these headers: `X-AFV-CallSid`, `X-AFV-Session` (voiceSessionId),
`X-AFV-VoiceCallId` (Salesforce VoiceCall record), `X-AFV-Status`, `X-AFV-Reason`, `X-AFV-TraceId`, and one
`X-AFV-Ctx-<key>` per value the agent stored in `callContextData`. Your contact centre can pop the VoiceCall
record from `X-AFV-VoiceCallId`. Set `OUTCOME_WEBHOOK_URL` to also receive every call's outcome as JSON.

Check: after a handoff, `https://<your-host>/connect?CallSid=<CallSid>` shows exactly what Exotel received.

## SIP instead of WebSocket

If your Salesforce org uses a SIP trunk, point the Exotel **Connect** applet's Dynamic URL at
`https://<your-host>/sip-connect` and set `SIP_TRUNK_SID` in `.env`. The serializer returns the trunk and a
per-call `User-to-User` header (hex-encoded `{orgId, scrt2Domain, token}`) for Salesforce.

## Salesforce references

- [Assign Contact Center Permission Sets for Salesforce Voice](https://help.salesforce.com/s/articleView?id=service.voice_setup_assign_permissions.htm&language=en_US)
- [Connect a Service Agent to Partner Telephony](https://help.salesforce.com/s/articleView?language=en_US&id=ai.agent_connect_telephony_parent.htm&type=5)
- [Configure Call Routing and Call Escalation for the Agent](https://help.salesforce.com/s/articleView?language=en_US&id=ai.agent_call_routing_escalation.htm&type=5)
- [Route Calls with Omni-Channel Flows](https://help.salesforce.com/s/articleView?id=sf.voice_routing_flows.htm&language=en_US&type=5)
- [Omni-Channel Flow Missing in Telephony Connections](https://help.salesforce.com/s/articleView?id=005316594&language=en_US&type=1)
- [Agentforce Voice for Agent Script: Route Real Phone Calls to Your Agent](https://developer.salesforce.com/blogs/2026/10/agentforce-voice-for-agent-script-route-real-phone-calls-to-your-agent)
