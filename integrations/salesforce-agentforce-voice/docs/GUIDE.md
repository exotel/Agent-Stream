# Exotel + Salesforce Agentforce Voice: complete setup guide

Put your **Salesforce Agentforce voice agent** on a real phone number with **Exotel**. Callers dial your
Exotel number, talk to the agent, and when the agent escalates, Exotel transfers them to a human, with the
conversation context.

```text
Caller ──► Exotel number ──► Voicebot applet ──► Bridge (this project) ──► Salesforce Agentforce Voice agent
                                    │
                                    └─► Passthru ──► 200: Connect applet ──► your human agents (number or SIP trunk + context)
                                                 │     (agent escalated, or bot failed)
                                                 └─► 302: Hangup
```

**Who this is for:** anyone. Admins can follow the numbered steps and copy-paste; developers can skip to
[For developers](#for-developers).
**Time:** about 2 hours of your work, plus waiting for Exotel KYC and for Salesforce to enable the feature.

| You will need | Where you get it |
|---|---|
| An Exotel account, KYC approved, with a phone number | Part A |
| A Salesforce org with Agentforce and voice licences | Part B |
| A computer or server that stays on, with internet | Part C (a laptop is fine for testing) |

---

## Part A — Exotel account and number

1. **Sign up** at [exotel.com](https://exotel.com) (Sign up / Start free trial) and log in at
   [my.exotel.com](https://my.exotel.com).
2. **Complete KYC.** In the dashboard, upload your business documents when prompted. Numbers and live calls
   work only after KYC is approved (usually 1–3 working days).
3. **Get a number (ExoPhone).** Dashboard → **ExoPhones** → buy a virtual number. Write it down in
   international format, e.g. `+918012345678`.
4. **Find your Account SID.** Dashboard → **API Settings**. It looks like `yourcompany1`. Write it down.
5. **Check the Voicebot applet.** Open **App Bazaar** → create a new flow → look for the **Voicebot** applet in
   the left panel. If it is not there, email Exotel support (hello@exotel.in) and ask them to enable
   **Voicebot / AgentStream** on your account.
6. *(Optional, for transfers to a contact centre over SIP)* Ask Exotel support for a **SIP trunk** to your
   contact centre and note its **trunk SID** (looks like `trmum…`). Without a trunk you can transfer to normal
   phone numbers instead.

## Part B — Salesforce

### B1. Licences and access

Check Setup → Company Information → **User Licenses** and **Permission Set Licenses**. Ask your Salesforce
account team for anything missing.

| Need | Why |
|---|---|
| Service Cloud with **Omni-Channel** | Routes the call to the agent |
| **Agentforce** with Agentforce Service Agent (Einstein Agent User licence) | The agent and its agent user |
| **Salesforce Voice User (Partner Telephony)** | Voice calls from a partner (Exotel) |
| Permission sets **Contact Center Admin (Partner Telephony)** (admin) and **Contact Center Rep (Partner Telephony)** (human reps) | Set up voice, take escalated calls |
| **Partner WebSocket (Agentforce Voice Streaming API)** enabled for your org | Lets Exotel stream calls to Agentforce. **Raise a case with Salesforce to enable it** |

Write down your **15-character Org ID** (Setup → Company Information) and your **My Domain**: the first
part of your Setup address. `https://acme.my.salesforce-setup.com/…` → My Domain is `acme`.

Turn on partner telephony: Setup → Quick Find **Partner Telephony Setup** → enable. You do **not** need a
contact center (skip any "import a contact center XML file" prompt).

### B2. Create the voice agent

1. Setup → **Agentforce Agents** → **New** → **Agentforce Service Agent**. Give it its own agent user.
2. Add the topics and actions it needs (and a Data Library if it answers from your knowledge).
3. **Voice Settings**: choose language and voice.
4. **Commit and Activate** the agent.

### B3. Create the routing flows

**Inbound flow** — Setup → Flows → New → **Omni-Channel Flow**, name it `Voice inbound`:
1. New resource → Variable `recordId`, type **Text**, tick **Available for input**.
2. Add **Route Work**: How many records **Single**; Record ID Variable `{!recordId}`; Service Channel
   **Phone** (`sfdc_phone`); Route To **Agentforce Service Agent** → your agent; Fallback Queue: a queue
   that supports **VoiceCall**.
3. **Save** and **Activate**.

**Escalation flow** (sends callers to humans) — another Omni-Channel Flow, `Voice escalation`, with Text input
variables `recordId` and `disconnectReason`, routing to your human queue. Save and Activate.

**Link them to the agent** — Agentforce Builder → your agent → **Connections → Telephony**: Inbound Routing =
`Voice inbound`; Escalations = `Voice escalation`; Adaptive Response Formats = **Voice Response**.

> Flow not listed there? Omni-Channel was switched on before the voice licences arrived. Turn Omni-Channel
> off and on again (Setup → Omni-Channel Settings).

### B4. Create the voice channel

You need the **certificate** printed by the bridge in Part C, step 3. Do Part C first, or come back here.

Setup → **Feature Settings → Service → Voice → Agentforce Voice Setup**
(`https://<MyDomain>.my.salesforce-setup.com/lightning/setup/ServiceCloudVoiceAgentforce/home`) → **New Channel**:

| Field | Enter |
|---|---|
| Channel Name | `Exotel` |
| Developer Name | `Exotel_voice` |
| Type | **External Voice** |
| Messaging Platform Key | Your Exotel number from Part A, e.g. `+918012345678` |
| Public Key | The whole certificate from Part C, from `-----BEGIN CERTIFICATE-----` to `-----END CERTIFICATE-----` |
| Routing Type / Flow Definition | **Omni-Flow** / `Voice inbound` |

**Save**, then click **Activate** (top right) so the channel shows **Active**. Wait **15 minutes** before the
first call (Salesforce caches certificates).

## Part C — Start the bridge

On a Mac or Linux computer (a cloud VM for production) with Python 3.11+ and `git`:

```sh
git clone https://github.com/exotel/Agent-Stream.git
cd Agent-Stream/integrations/salesforce-agentforce-voice
brew install cloudflared        # macOS; Linux: see the link the script prints. Skip if you have your own https host.
./quickstart.sh
```

It asks for your **My Domain**, **Org ID**, **Exotel number**, **Account SID** and (optional) **trunk SID**,
then prints everything you need:

```text
1) Salesforce: paste this certificate into your channel's Public Key (Agentforce Voice Setup):
-----BEGIN CERTIFICATE-----
...
-----END CERTIFICATE-----

2) Exotel flow (App Bazaar) - copy these:
   Voicebot applet URL : wss://<host>/<account_sid>/exotel?sample-rate=24000
   Passthru applet URL : https://<host>/passthru
   Connect applet      : Dynamic URL https://<host>/connect

3) Check and watch:
   Health    : https://<host>/health
   Dashboard : https://<host>/dashboard?token=...
```

- Paste the certificate into the Salesforce channel (Part B4).
- Keep this computer on and awake while calls run. `./quickstart.sh stop` stops it; `./quickstart.sh` starts
  it again and prints the URLs (the free tunnel address changes each time; update Exotel when it does).
- **Production:** run it on a server with your own HTTPS address: `PUBLIC_URL=https://voice.yourcompany.com ./quickstart.sh`
  (behind a load balancer or reverse proxy on port 8080), or with Docker (see the README).

> **Never share `keys/afv.key` or `.env`.** Only the certificate goes to Salesforce.

## Part D — Build the Exotel call flow

[my.exotel.com](https://my.exotel.com) → **App Bazaar** → **Create new flow**:

1. Drag in **Voicebot**. URL = the **Voicebot applet URL** printed in Part C. Sample rate = **24000**.
2. After it, **Passthru**. URL = the **Passthru applet URL**.
   - **If 200** (agent escalated, or the bot failed — see `BOT_FAILURE_ACTION`) → **Connect** applet → choose **Dynamic URL** → paste the **Connect** URL
     in both Primary and Fallback. It dials your trunk (or set `HANDOFF_NUMBERS` in `.env` to dial numbers).
   - **If 302** (agent finished or caller hung up) → **Hangup**.
   - If Agentforce is down or errors, the caller still reaches a human by default (`BOT_FAILURE_ACTION=human`);
     the human sees `X-AFV-Status=BOT_FAILED` and `X-AFV-Reason` in the SIP headers. Set `hangup` to end those calls instead.
3. **Save** the flow. Go to **ExoPhones**, open your number, and set its flow to this one.

## Part E — Test

Call your Exotel number:

| Try | You should hear / see |
|---|---|
| Just call | After 4–5 seconds (Salesforce starting the session) the agent greets you |
| Talk for 2–3 turns | Natural replies |
| Speak while the agent is talking | The agent stops (barge-in) |
| Ask for a human | "Transferring…", then your Connect destination rings |
| Say goodbye | The call ends |

Watch it live on the **Dashboard** link. In Salesforce, the call appears as a **VoiceCall** record.

## Context for your human agents

When the agent escalates, the **Connect** URL sends your SIP trunk these headers (names configurable with
`HANDOFF_HEADER_PREFIX`):

| Header | Value |
|---|---|
| `X-AFV-CallSid` | Exotel call id |
| `X-AFV-Session` | Salesforce voice session id |
| `X-AFV-VoiceCallId` | **Salesforce VoiceCall record id**: open it to see the conversation |
| `X-AFV-Status`, `X-AFV-Reason` | e.g. `HANDOFF`, `REASON_CALL_ESCALATED` |
| `X-AFV-TraceId` | Trace id shared with Salesforce |
| `X-AFV-Ctx-<name>` | Anything the agent saved in `callContextData` (e.g. a summary) |

To send the same details to a CRM or ticketing tool, set `OUTCOME_WEBHOOK_URL` in `.env`: every finished call
is POSTed there as JSON. To see what one call sent: `https://<host>/connect?CallSid=<CallSid>`.

## Troubleshooting

Every call is one line in `logs/calls.jsonl` (`grep <CallSid> logs/calls.jsonl`) and on the dashboard,
with `statusReason`, Salesforce `voiceSessionId` and `traceId`.

| What happens | statusReason | Cause | Fix |
|---|---|---|---|
| Call drops within 1 s | `AFV_HANDSHAKE_HTTP_404` | Salesforce hasn't enabled the partner WebSocket, or wrong My Domain | Ask Salesforce to enable it; check My Domain in `.env` |
| Call drops within 1 s | `AFV_HANDSHAKE_HTTP_401` | Certificate missing on the channel / not cached yet; channel not **Active**; Messaging Platform Key ≠ your number; wrong Org ID; computer clock wrong | Re-check B4, wait 15 min, sync the clock |
| Call drops after ~4 s | `REASON_INVALID_REQUEST` | Sample rate not 24000/8000, or a Salesforce-side issue | Set the Voicebot sample rate to 24000; else send Salesforce the `voiceSessionId` |
| Call drops after ~4 s | `REASON_CHANNEL_NOT_FOUND` | No active channel for your number | Activate the channel; number must match exactly |
| Call drops at once | `EXOTEL_ACCOUNT_NOT_ALLOWED` / `MISMATCH` | Account SID in the URL or `.env` is wrong | Re-run `./quickstart.sh` after fixing `ALLOWED_EXOTEL_ACCOUNT_SIDS` |
| Silence, then the agent | (setup ≈ 4–5 s) | Salesforce session start-up | Expected today |
| Silence for the whole call | session up, no agent audio | Agent or flow not active; Route Work not pointing at the agent | Activate both; check Route To |
| Escalation hangs up | `handoff` | Passthru branches swapped, or Connect not set | 200 → Connect, 302 → Hangup |
| Nothing reaches the bridge | — | Computer asleep, tunnel restarted, or URL changed | Run `./quickstart.sh` again and update the Exotel URLs |

**When asking for help:** send Salesforce the `voiceSessionId`, `traceId` and time; send Exotel the CallSid.
Never send `keys/afv.key` or `.env`.

## For developers

- Code, settings and endpoints: [`../README.md`](../README.md). All settings: [`../.env.example`](../.env.example).
- Every event, message body and HTTP reply, with measured latency: [`PROTOCOL.md`](PROTOCOL.md).
- Run without Salesforce or a phone: `./run_local_test.sh` (mock Salesforce + simulated Exotel calls).
- Docker: `docker build -t afv-bridge . && docker run --env-file .env -v $PWD/keys:/app/keys:ro -p 8080:8080 afv-bridge`.
- Scale: several instances behind a load balancer (health check `/ready`) with `OUTCOME_REDIS_URL` set.
- SIP instead of WebSocket: Connect applet Dynamic URL `/sip-connect` with `SIP_TRUNK_SID` (hex `User-to-User` UUI).
- Security notes and scan results: [`../SECURITY.md`](../SECURITY.md).

## Salesforce references

- [Assign Contact Center Permission Sets for Salesforce Voice](https://help.salesforce.com/s/articleView?id=service.voice_setup_assign_permissions.htm&language=en_US)
- [Connect a Service Agent to Partner Telephony](https://help.salesforce.com/s/articleView?language=en_US&id=ai.agent_connect_telephony_parent.htm&type=5)
- [Configure Call Routing and Call Escalation for the Agent](https://help.salesforce.com/s/articleView?language=en_US&id=ai.agent_call_routing_escalation.htm&type=5)
- [Route Calls with Omni-Channel Flows](https://help.salesforce.com/s/articleView?id=sf.voice_routing_flows.htm&language=en_US&type=5)
- [Omni-Channel Flow Missing in Telephony Connections](https://help.salesforce.com/s/articleView?id=005316594&language=en_US&type=1)
