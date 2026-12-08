#!/usr/bin/env python3
"""Simulates the Exotel Voicebot applet side of a call, for local testing of AFV Serializer.

Usage: python3 exotel_sim.py [--url ws://localhost:8080/exotel] [--rate 24000] --scenario SCENARIO
Scenarios:
  hangup   caller talks 3 s then hangs up (expects AFV stop; outcome caller_hangup)
  handoff  caller presses 9 (mock AFV escalates; expects socket close and /passthru 200)
  end      caller presses # (mock AFV ends; expects socket close and /passthru 302)
  bargein  caller presses 1 (mock AFV sends clear; expects Exotel clear) then hangs up
  garbage  like hangup, but also sends non-JSON, non-object and bad-base64 frames (call must survive)
  idle     caller goes silent without stop (expects the bridge to end the call: EXOTEL_IDLE_TIMEOUT)
  earlydtmf presses # right after start, before AFV is ready (DTMF must be replayed: outcome ended)
Passthru is queried the moment the socket closes, like Exotel does.
Exits non-zero if an expectation fails.
"""
import argparse
import asyncio
import base64
import json
import math
import struct
import sys
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlparse

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed


def caller_audio(rate: int, ms: int, t0: float) -> bytes:
    n = rate * ms // 1000
    return b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 300 * (t0 + i / rate)))) for i in range(n))


async def run(url: str, rate: int, scenario: str, token: str = "") -> int:
    call_sid = "simcall" + uuid.uuid4().hex[:12]
    stream_sid = "simstream" + uuid.uuid4().hex[:8]
    sep = "&" if "?" in url else "?"
    ws_url = f"{url}{sep}sample-rate={rate}"
    stats = {"media": 0, "bytes": 0, "bad_chunks": 0, "marks": [], "clears": 0}
    played_until = time.monotonic()
    mark_tasks = []
    closed = asyncio.Event()

    async with ws_connect(ws_url, max_size=1 << 20, ping_interval=None) as ws:
        async def send(msg):
            await ws.send(json.dumps(msg))

        async def echo_mark_later(name, at):
            await asyncio.sleep(max(0, at - time.monotonic()))
            await send({"event": "mark", "sequence_number": 0, "stream_sid": stream_sid, "mark": {"name": name}})

        async def receiver():
            nonlocal played_until
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    ev = msg.get("event")
                    # Exotel decodes bot frames into Go structs with string fields; a wrong type ends the stream
                    bad = [k for k, v in (("sequence_number", msg.get("sequence_number")),
                                          ("stream_sid", msg.get("stream_sid")),
                                          *(((f"media.{k}", (msg.get("media") or {}).get(k))
                                             for k in ("chunk", "timestamp", "payload"))))
                           if v is not None and not isinstance(v, str)]
                    if bad:
                        stats["type_errors"] = stats.get("type_errors", 0) + 1
                        print(f"  !! Exotel would drop the stream: non-string {bad}")
                        await ws.close()
                        break
                    if ev == "media":
                        data = base64.b64decode(msg["media"]["payload"])
                        stats["media"] += 1
                        stats["bytes"] += len(data)
                        if len(data) % 320 or len(data) < 3200:
                            stats["bad_chunks"] += 1
                        played_until = max(played_until, time.monotonic()) + len(data) / (rate * 2)
                    elif ev == "mark":
                        name = msg["mark"]["name"]
                        stats["marks"].append(name)
                        mark_tasks.append(asyncio.create_task(echo_mark_later(name, played_until)))
                    elif ev == "clear":
                        stats["clears"] += 1
                        played_until = time.monotonic()
                        for t in mark_tasks:
                            t.cancel()
                        print("  <- clear (playback flushed)")
            except ConnectionClosed:
                pass
            closed.set()

        recv_task = asyncio.create_task(receiver())
        await send({"event": "connected"})
        await send({"event": "start", "sequence_number": 1, "stream_sid": stream_sid,
                    "start": {"stream_sid": stream_sid, "call_sid": call_sid, "account_sid": "simaccount",
                              "from": "09876543210", "to": "08012345678",
                              "custom_parameters": {"orderId": "A123"},
                              "media_format": {"encoding": "base64", "sample_rate": str(rate), "bit_rate": "128kbps"}}})
        print(f"call {call_sid}: connected+start sent ({rate} Hz), scenario={scenario}")

        if scenario == "earlydtmf":
            await send({"event": "dtmf", "sequence_number": 2, "stream_sid": stream_sid,
                        "dtmf": {"duration": "120", "digit": "#"}})
            print("  -> dtmf # (immediately after start)")
        seq, t_audio = 3, 0.0
        dtmf_at = {"handoff": ("9", 2.0), "end": ("#", 2.0), "bargein": ("1", 1.5)}.get(scenario)
        talk_for = {"bargein": 6.0, "hangup": 3.0, "garbage": 3.0, "idle": 1.0}.get(scenario, 10.0)
        t0 = time.monotonic()
        dtmf_sent = False
        while time.monotonic() - t0 < talk_for and not closed.is_set():
            payload = base64.b64encode(caller_audio(rate, 100, t_audio)).decode()
            try:
                await send({"event": "media", "sequence_number": seq, "stream_sid": stream_sid,
                            "media": {"chunk": seq - 1, "timestamp": str(int(t_audio * 1000)), "payload": payload}})
            except ConnectionClosed:
                break
            seq += 1
            t_audio += 0.1
            if dtmf_at and not dtmf_sent and time.monotonic() - t0 >= dtmf_at[1]:
                print(f"  -> dtmf {dtmf_at[0]}")
                await send({"event": "dtmf", "sequence_number": seq, "stream_sid": stream_sid,
                            "dtmf": {"duration": "120", "digit": dtmf_at[0]}})
                seq += 1
                dtmf_sent = True
            if scenario == "garbage" and seq == 8:
                print("  -> garbage frames")
                await ws.send("not json at all")
                await ws.send("[1, 2, 3]")
                await send({"event": "media", "stream_sid": stream_sid, "media": {"payload": "!!!not-base64!!!"}})
                await send({"event": "media", "stream_sid": stream_sid, "media": None})
            await asyncio.sleep(0.1)

        if not closed.is_set() and scenario in ("hangup", "bargein", "garbage"):
            print("  -> stop (caller hangup)")
            await send({"event": "stop", "sequence_number": seq, "stream_sid": stream_sid,
                        "stop": {"call_sid": call_sid, "account_sid": "simaccount", "reason": "callended"}})
            await ws.close()
        if scenario == "idle":
            print("  .. caller silent, socket left open")
        try:
            await asyncio.wait_for(closed.wait(), 30)
        except asyncio.TimeoutError:
            print("FAIL: socket never closed")
        recv_task.cancel()

    base = urlparse(url)
    if base.scheme not in ("ws", "wss"):
        raise SystemExit("--url must be ws:// or wss://")
    http = f"{'https' if base.scheme == 'wss' else 'http'}://{base.hostname}:{base.port or (443 if base.scheme == 'wss' else 80)}"
    try:  # immediately, like Exotel's Passthru applet
        with urllib.request.urlopen(f"{http}/passthru?CallSid={call_sid}") as resp:  # nosec B310: http(s) only, checked above
            passthru = resp.status
    except urllib.error.HTTPError as exc:
        passthru = exc.code
    await asyncio.sleep(1.0)
    req = urllib.request.Request(f"{http}/outcome?CallSid={call_sid}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req) as resp:  # nosec B310: http(s) only, checked above
        outcome = json.loads(resp.read())

    print(f"agent audio frames={stats['media']} bytes={stats['bytes']} bad_chunks={stats['bad_chunks']} "
          f"marks={stats['marks']} clears={stats['clears']}")
    print(f"outcome={json.dumps(outcome)}")
    print(f"passthru HTTP {passthru}")

    expect = {"hangup": ("caller_hangup", 302), "handoff": ("handoff", 200),
              "end": ("ended", 302), "bargein": ("caller_hangup", 302), "garbage": ("caller_hangup", 302),
              "idle": ("caller_hangup", 302), "earlydtmf": ("ended", 302)}[scenario]
    failures = []
    if stats.get("type_errors"):
        failures.append("non-string fields sent to Exotel (Exotel ends the stream)")
    if stats["media"] == 0:
        failures.append("no agent audio received")
    if stats["bad_chunks"]:
        failures.append(f"{stats['bad_chunks']} chunks not Exotel-legal (320-multiple, >=3200)")
    if "greeting-end" not in stats["marks"]:
        failures.append("greeting mark not received")
    if scenario == "idle" and outcome.get("statusReason") != "EXOTEL_IDLE_TIMEOUT":
        failures.append(f"statusReason {outcome.get('statusReason')} != EXOTEL_IDLE_TIMEOUT")
    if scenario == "garbage" and outcome.get("stats", {}).get("bad_frames", 0) < 3:
        failures.append(f"bad_frames {outcome.get('stats', {}).get('bad_frames')} < 3")
    if scenario == "bargein" and stats["clears"] == 0:
        failures.append("no clear received")
    if outcome.get("result") != expect[0]:
        failures.append(f"outcome {outcome.get('result')} != {expect[0]}")
    if passthru != expect[1]:
        failures.append(f"passthru {passthru} != {expect[1]}")
    print("PASS" if not failures else "FAIL: " + "; ".join(failures))
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://localhost:8080/exotel")
    ap.add_argument("--rate", type=int, default=24000)
    ap.add_argument("--scenario", default="hangup",
                    choices=["hangup", "handoff", "end", "bargein", "garbage", "idle", "earlydtmf"])
    ap.add_argument("--token", default="", help="ADMIN_TOKEN for /outcome")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args.url, args.rate, args.scenario, args.token)))


if __name__ == "__main__":
    main()
