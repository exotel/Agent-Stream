#!/usr/bin/env python3
"""Mock Salesforce AFV WSS gateway, for testing AFV Serializer before the real sandbox exists.

Follows the AFV Streaming API guide v1.2:
  - validates the RS256 JWT + handshake headers at the HTTP upgrade (401 on failure)
  - enforces order: initiate -> initiate_response -> connected -> start -> media
  - rejects unsupported formats with close 1008
  - plays a 1 s greeting tone + mark, then echoes caller audio back as agent audio
DTMF commands from the caller:  1 = barge-in (clear)   9 = HANDOFF disconnect   # = ENDED disconnect

Env: MOCK_PORT (9090), MOCK_PUBLIC_CERT (path to the .crt matching the serializer's private key)
"""
import asyncio
import base64
import json
import logging
import math
import os
import re
import struct
import uuid

import jwt
from cryptography import x509
from websockets.asyncio.server import serve as ws_serve

from codec import pcm16_to_ulaw

log = logging.getLogger("mock-afv")
PATH = "/voice-bot/ws/v1/session"
FORMATS = {("pcm16", "24000"), ("audio/x-mulaw", "8000")}
if os.environ.get("MOCK_ALLOW_PCM16_16K", "true").lower() == "true":  # Salesforce guide: 24000/8000 only
    FORMATS.add(("pcm16", "16000"))


def load_public_key():
    path = os.environ.get("MOCK_PUBLIC_CERT", "")
    if not path:
        log.warning("MOCK_PUBLIC_CERT not set: JWT signature NOT verified")
        return None
    with open(path, "rb") as fh:
        return x509.load_pem_x509_certificate(fh.read()).public_key()


PUBLIC_KEY = None


def tone(fmt, seconds=1.0, freq=440.0) -> bytes:
    rate = int(fmt[1])
    pcm = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate)))
                   for i in range(int(rate * seconds)))
    return pcm if fmt[0] == "pcm16" else pcm16_to_ulaw(pcm)


async def process_request(conn, request):
    headers = request.headers
    if request.path.split("?")[0] != PATH:
        return conn.respond(404, "not found\n")
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        log.warning("401: missing bearer token")
        return conn.respond(401, "Unauthorized\n")
    try:
        opts = {"require": ["exp", "iss"], "verify_signature": PUBLIC_KEY is not None}
        claims = jwt.decode(auth[7:], PUBLIC_KEY, algorithms=["RS256"], options=opts)
    except jwt.PyJWTError as exc:
        log.warning("401: bad JWT: %s", exc)
        return conn.respond(401, "Unauthorized\n")
    if not re.match(r"^[0-9A-Za-z]{15}$", str(claims.get("iss", ""))):
        log.warning("401: iss is not a 15-char org id")
        return conn.respond(401, "Unauthorized\n")
    scheme = "SCV" if claims.get("sub") else "Non-SCV"
    missing = [h for h in ("To-Address", "From-Address", "Client-Id") if not headers.get(h)]
    if not headers.get("x-client-trace-id"):  # optional at Salesforce; the serializer always sends it
        log.warning("handshake without x-client-trace-id")
    if missing:
        log.warning("401: missing headers %s", missing)
        return conn.respond(401, "Unauthorized\n")
    # Live Salesforce (8 Dec 2026): To-Address = channel key verbatim (+E.164 here; tel: -> 401),
    # From-Address: bare E.164 (Salesforce's reference proxy) or a tel:/sip: URI; both accepted.
    bad = [] if re.match(r"^\+\d{6,15}$", headers["To-Address"]) else ["To-Address"]
    if not re.match(r"^(\+\d{6,15}|tel:\+?\d{3,15}|sip:.+@.+)$", headers["From-Address"]):
        bad.append("From-Address")
    if bad:
        log.warning("401: bad %s (To-Address plain E.164, From-Address tel:/sip: URI): %s", bad,
                    [headers[h] for h in bad])
        return conn.respond(401, "Unauthorized\n")
    log.info("handshake OK (%s) iss=%s To=%s From=%s Client-Id=%s", scheme, claims["iss"],
             headers["To-Address"], headers["From-Address"], headers["Client-Id"])
    return None


async def session(ws):
    sid = str(uuid.uuid4())
    stream_sid, fmt, state = None, None, "await_initiate"
    turn = str(uuid.uuid4())
    caller_bytes = 0

    async def send(msg):
        await ws.send(json.dumps(msg))

    async def agent_audio(data: bytes, frame: int):
        for i in range(0, len(data), frame):
            await send({"event": "media", "sequenceNumber": None,
                        "media": {"turnId": turn, "track": "inbound", "chunk": None, "timestamp": None,
                                  "payload": base64.b64encode(data[i:i + frame]).decode()}})

    async def disconnect(status, reason):
        log.info("[%s] -> disconnect %s %s", sid[:8], status, reason)
        await send({"event": "disconnect", "voiceSessionId": sid, "asaVoiceCallId": "0LQmock" + sid[:8],
                    "status": status, "statusReason": reason, "callContextData": {"mock": "true"}})
        await ws.close(1000)

    async for raw in ws:
        msg = json.loads(raw)
        ev = msg.get("event")
        if state == "await_initiate":
            if ev != "initiate":
                log.error("[%s] PROTOCOL: first message was %r, not initiate", sid[:8], ev)
                return await ws.close(1008, "initiate must be first")
            mf = msg.get("mediaFormat") or {}
            fmt = (str(mf.get("encoding", "audio/x-mulaw")).lower(), str(mf.get("sampleRate", "8000")))
            log.info("[%s] initiate callId=%s format=%s context=%s", sid[:8], msg.get("callId"), fmt,
                     msg.get("callContextData"))
            ok = fmt in FORMATS
            await send({"event": "initiate_response", "clientCallId": msg.get("callId"), "voiceSessionId": sid,
                        "status": "Success" if ok else "Failure",
                        "statusReason": "REASON_SESSION_INITIATED" if ok else "REASON_INVALID_REQUEST"})
            if not ok:
                return await ws.close(1008, "unsupported media format")
            state = "await_connected"
        elif state == "await_connected":
            if ev != "connected":
                log.error("[%s] PROTOCOL: expected connected, got %r", sid[:8], ev)
                return await ws.close(1008, "connected expected")
            state = "await_start"
        elif state == "await_start":
            if ev != "start":
                log.error("[%s] PROTOCOL: expected start, got %r", sid[:8], ev)
                return await ws.close(1008, "start expected")
            start = msg.get("start") or {}
            stream_sid = start.get("streamSid")
            mf = start.get("mediaFormat") or {}
            sfmt = (str(mf.get("encoding", fmt[0])).lower(), str(mf.get("sampleRate", fmt[1])))
            if sfmt != fmt or not stream_sid:
                log.error("[%s] PROTOCOL: bad start %s", sid[:8], start)
                return await ws.close(1008, "bad start")
            log.info("[%s] start streamSid=%s -> greeting", sid[:8], stream_sid)
            state = "streaming"
            frame = 960 if fmt[0] == "pcm16" else 160  # 20 ms
            await agent_audio(tone(fmt), frame)
            await send({"event": "mark", "streamSid": stream_sid, "mark": {"name": "greeting-end"}})
        elif state == "streaming":
            if ev == "media":
                data = base64.b64decode(msg["media"]["payload"])
                caller_bytes += len(data)
                await agent_audio(data, len(data) or 1)  # echo
            elif ev == "dtmf":
                digit = (msg.get("dtmf") or {}).get("digit")
                log.info("[%s] dtmf %s", sid[:8], digit)
                if digit == "1":
                    await send({"event": "clear", "streamSid": stream_sid})
                    await send({"event": "mark", "streamSid": stream_sid, "mark": {"name": "after-clear"}})
                elif digit == "9":
                    return await disconnect("HANDOFF", "REASON_CALL_ESCALATED")
                elif digit == "#":
                    return await disconnect("ENDED", "REASON_BOT_TERMINATE_SEMANTIC")
            elif ev == "mark":
                log.info("[%s] mark echoed by client: %s", sid[:8], (msg.get("mark") or {}).get("name"))
            elif ev == "stop":
                log.info("[%s] stop from client (caller hangup), caller audio %d bytes", sid[:8], caller_bytes)
                return await ws.close(1000)
            else:
                log.warning("[%s] unexpected event %r", sid[:8], ev)


async def main():
    global PUBLIC_KEY
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    PUBLIC_KEY = load_public_key()
    port = int(os.environ.get("MOCK_PORT", "9090"))
    async with ws_serve(session, os.environ.get("MOCK_HOST", "127.0.0.1"), port, process_request=process_request,
                                max_size=1 << 20, compression=None):
        log.info("mock AFV listening on ws://localhost:%d%s", port, PATH)
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
