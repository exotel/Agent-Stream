#!/usr/bin/env python3
"""AFV Serializer: bridges an Exotel Voicebot applet WebSocket to Salesforce
Agentforce Voice (AFV) Streaming API WebSocket, one AFV session per call.

Exotel connects to us (plain wss, no auth in the URL). We validate the call,
sign an RS256 JWT, open the AFV WebSocket, translate events both ways, and
record how each call ended so the next applet (Passthru) can route a handoff.

HTTP endpoints on the same port:
  GET /health                  -> liveness: {"ok": true, "activeCalls": n, "draining": bool}
  GET /ready                   -> readiness for a load balancer: 200, or 503 when draining / full
  GET /passthru?CallSid=<sid>  -> 200 = send to a human (AFV handoff, or bot failure when BOT_FAILURE_ACTION=human),
                                  302 = hang up (agent ended, caller hung up, rejected call)  (called by Exotel)
  GET /outcome?CallSid=<sid>   -> JSON outcome of the AFV session for that call     (admin)
  GET /metrics                 -> Prometheus metrics                                  (admin)
  GET /calls                   -> active + recent calls (JSON)                        (admin)
  GET /dashboard               -> live HTML dashboard                                 (admin)
"admin" endpoints require ADMIN_TOKEN (Authorization: Bearer <token> or ?token=) when it is set.
"""
import asyncio
import base64
import binascii
import hmac
import json
import logging
import os
import re
import signal
import time
import urllib.request
import uuid
from collections import deque
from urllib.parse import parse_qs, quote, urlparse

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from codec import AFV_FORMATS, AudioPath
from observability import (DASHBOARD_HTML, AudioRecorder, CallTrace, Metrics, ProcessStats, setup_logging,
                           start_loop_lag_monitor)
from outcome_store import make_outcome_store

log = logging.getLogger("afv-serializer")

END_MARK = "afv-serializer-end"
ORG_ID_RE = re.compile(r"^[0-9A-Za-z]{15}$")
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9_.:-]")
FRAME_ERRORS = (ValueError, TypeError, KeyError, AttributeError, binascii.Error)


# --------------------------------------------------------------------------- config

def load_env_file(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self) -> None:
        e = os.environ.get
        self.listen_host = e("LISTEN_HOST", "0.0.0.0")  # nosec B104: server; Exotel must reach it (put it behind a TLS LB)
        self.listen_port = int(e("LISTEN_PORT", "8080"))
        self.exotel_path = e("EXOTEL_WS_PATH", "/exotel")
        # Voicebot URL may carry the account: wss://host/<account_sid>/exotel?sample-rate=24000
        self.require_account_in_path = _bool(e("REQUIRE_ACCOUNT_IN_PATH", "false"))
        self.allowed_accounts = {s.strip() for s in e("ALLOWED_EXOTEL_ACCOUNT_SIDS", "").split(",") if s.strip()}
        self.exotel_default_rate = int(e("EXOTEL_SAMPLE_RATE", "24000"))
        self.exotel_out_chunk_ms = int(e("EXOTEL_OUT_CHUNK_MS", "100"))
        # Wait this long for more agent audio before padding and sending a short (<3200 B) tail. Lower = the
        # end of each agent sentence reaches the caller sooner; keep it above Salesforce's frame gap.
        self.exotel_tail_flush_ms = int(e("EXOTEL_TAIL_FLUSH_MS", "50"))
        self.start_timeout = float(e("EXOTEL_START_TIMEOUT_SECONDS", "10"))
        self.exotel_idle_timeout = float(e("EXOTEL_IDLE_TIMEOUT_SECONDS", "20"))
        self.prebuffer_seconds = float(e("CALLER_PREBUFFER_SECONDS", "3"))
        self.drain_seconds = float(e("DRAIN_AGENT_AUDIO_SECONDS", "8"))
        self.max_call_seconds = float(e("MAX_CALL_SECONDS", "7200"))
        self.max_calls = int(e("MAX_CONCURRENT_CALLS", "200"))
        self.shutdown_grace = float(e("SHUTDOWN_GRACE_SECONDS", "60"))
        self.outcome_ttl = int(e("OUTCOME_TTL_SECONDS", "3600"))
        self.max_outcomes = int(e("MAX_OUTCOMES_IN_MEMORY", "200000"))
        self.outcome_redis_url = e("OUTCOME_REDIS_URL", "")
        self.passthru_wait = float(e("PASSTHRU_WAIT_SECONDS", "2"))
        self.country_code = e("DEFAULT_COUNTRY_CODE", "91")
        self.admin_token = e("ADMIN_TOKEN", "")
        self.mask_numbers = _bool(e("LOG_MASK_NUMBERS", "true"))

        self.afv_url = e("AFV_URL", "")
        self.afv_org_id = e("AFV_ORG_ID", "")
        self.afv_sub = e("AFV_SUB", "")
        self.afv_key_path = e("AFV_PRIVATE_KEY_PATH", "")
        self.afv_client_id = e("AFV_CLIENT_ID", "")
        self.afv_to_address = e("AFV_TO_ADDRESS", "")
        # Salesforce's reference proxy sends bare E.164 for both; set AFV_FROM_SCHEME=tel: for a URI form.
        # To-Address stays verbatim: it is the certificate/channel lookup key (the channel's Messaging Platform Key).
        self.afv_from_scheme = e("AFV_FROM_SCHEME", "")
        self.afv_encoding = e("AFV_ENCODING", "auto").lower()
        self.afv_jwt_ttl = int(e("AFV_JWT_TTL_SECONDS", "180"))
        self.afv_5xx_retries = int(e("AFV_5XX_RETRIES", "2"))
        self.afv_connect_timeout = float(e("AFV_CONNECT_TIMEOUT_SECONDS", "5"))
        self.afv_initiate_timeout = float(e("AFV_INITIATE_TIMEOUT_SECONDS", "10"))
        self.afv_setup_deadline = float(e("AFV_SETUP_DEADLINE_SECONDS", "15"))
        self.afv_ping_interval = float(e("AFV_PING_INTERVAL_SECONDS", "20")) or None
        self.afv_private_key = None
        # SIP path: Connect applet Dynamic URL (/sip-connect) -> Exotel SIP trunk -> Salesforce, UUI header with JWT.
        self.sip_trunk_sid = e("SIP_TRUNK_SID", "")
        self.sip_uui_header = e("SIP_UUI_HEADER", "User-to-User")
        self.sip_jwt_ttl = int(e("SIP_JWT_TTL_SECONDS", "300"))
        self.sip_record = e("SIP_RECORD", "true").lower() == "true"
        self.sip_recording_channels = e("SIP_RECORDING_CHANNELS", "dual")
        # Human handoff: Connect applet Dynamic URL (/connect) -> trunk or numbers, with the AFV context as
        # custom SIP headers (trunk calls). Exotel limits: 10 headers, 800 B each, 4 KB total.
        self.handoff_trunk_sid = e("HANDOFF_TRUNK_SID", "")
        self.handoff_numbers = [n.strip() for n in e("HANDOFF_NUMBERS", "").split(",") if n.strip()]
        self.handoff_header_prefix = e("HANDOFF_HEADER_PREFIX", "X-AFV-")
        self.handoff_record = e("HANDOFF_RECORD", "true").lower() == "true"
        self.handoff_max_ringing = int(e("HANDOFF_MAX_RINGING_SECONDS", "45"))
        self.handoff_whisper = e("HANDOFF_WHISPER", "false").lower() == "true"
        # If Agentforce fails (handshake/initiate error, timeout, socket drop, or the bot never reached this
        # bridge), "human" sends the caller to the Connect applet (Passthru 200); "hangup" ends the call (302).
        self.bot_failure_action = e("BOT_FAILURE_ACTION", "human").lower()
        # Optional: POST every finished call's outcome (incl. Salesforce context) as JSON to your system.
        self.outcome_webhook_url = e("OUTCOME_WEBHOOK_URL", "")
        self.outcome_webhook_token = e("OUTCOME_WEBHOOK_TOKEN", "")

        here =os.path.dirname(os.path.abspath(__file__))
        self.log_dir = e("LOG_DIR", os.path.join(here, "logs"))
        self.log_format = e("LOG_FORMAT", "text").lower()
        self.log_level = e("LOG_LEVEL", "INFO").upper()
        self.record_audio_dir = e("RECORD_AUDIO_DIR", "")
        self.slow_setup_warn_ms = int(e("SLOW_SETUP_WARN_MS", "1500"))

    def validate(self) -> None:
        errors = []
        if not self.afv_url.startswith(("wss://", "ws://")):
            errors.append("AFV_URL must start with wss:// (ws:// only for the local mock)")
        if self.bot_failure_action not in ("human", "hangup"):
            errors.append("BOT_FAILURE_ACTION must be human or hangup")
        if not ORG_ID_RE.match(self.afv_org_id):
            errors.append("AFV_ORG_ID must be the 15-character Salesforce Org ID")
        if not self.afv_client_id:
            errors.append("AFV_CLIENT_ID is required")
        if self.afv_encoding not in ("auto", "passthrough", "pcm16", "audio/x-mulaw"):
            errors.append("AFV_ENCODING must be auto, passthrough, pcm16 or audio/x-mulaw")
        if self.max_calls < 1:
            errors.append("MAX_CONCURRENT_CALLS must be >= 1")
        if not self.afv_key_path or not os.path.exists(self.afv_key_path):
            errors.append(f"AFV_PRIVATE_KEY_PATH not found: {self.afv_key_path!r}")
        else:
            try:  # parse once: re-parsing the PEM on every call costs CPU at high call rates
                with open(self.afv_key_path, "rb") as fh:
                    self.afv_private_key = load_pem_private_key(fh.read(), password=None)
            except (ValueError, TypeError) as exc:
                errors.append(f"AFV_PRIVATE_KEY_PATH is not an unencrypted PEM private key: {exc}")
        if self.handoff_header_prefix.lower().startswith(("exotel-", "veeno-")):
            errors.append("HANDOFF_HEADER_PREFIX must not start with Exotel- or Veeno- (reserved by Exotel)")
        if self.outcome_webhook_url and not self.outcome_webhook_url.startswith(("https://", "http://localhost",
                                                                                 "http://127.0.0.1")):
            errors.append("OUTCOME_WEBHOOK_URL must be https:// (http only for localhost)")
        if errors:
            raise SystemExit("Config errors:\n  - " + "\n  - ".join(errors))
        if not self.allowed_accounts:
            log.warning("ALLOWED_EXOTEL_ACCOUNT_SIDS is empty: any caller who knows the URL can open AFV sessions")
        if not self.admin_token:
            log.warning("ADMIN_TOKEN is empty: /calls, /outcome, /metrics and /dashboard are open")


# --------------------------------------------------------------------------- helpers

def safe_id(value, default: str = "") -> str:
    """Peer-supplied ids go into logs, file paths and Redis keys: keep [A-Za-z0-9_.:-], max 64."""
    cleaned = _UNSAFE_ID.sub("", str(value or ""))[:64]
    return cleaned or default


def to_e164(number: str, country_code: str) -> str:
    """Exotel numbers ('09876543210', '+919876543210', '919876543210') -> '+919876543210'.
    Salesforce wants plain E.164 in To-Address/From-Address: no 'tel:' or 'sip:' prefix."""
    raw = re.sub(r"^(tel:|sip:)", "", str(number or "").strip()).split("@")[0]
    digits = re.sub(r"\D", "", raw)[:15]
    if not digits:
        return ""
    if raw.startswith("+"):
        return f"+{digits}"
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) == 10:
        return f"+{country_code}{digits}"
    return f"+{digits}"


def mask_number(number: str, enabled: bool) -> str:
    """'+919876543210' -> '+91******3210' for logs, dashboards and the call log."""
    if not enabled or not number:
        return number or ""
    s = str(number)
    return s if len(s) <= 6 else s[:3] + "*" * (len(s) - 7) + s[-4:]


def mint_jwt(cfg: Config) -> str:
    # Salesforce allows no clock skew: iat a few seconds in the past, short exp (guide: +180 s).
    now = int(time.time())
    claims = {"iss": cfg.afv_org_id, "iat": now - 5, "exp": now + cfg.afv_jwt_ttl, "jti": str(uuid.uuid4())}
    if cfg.afv_sub:  # SCV scheme; leave AFV_SUB empty for Non-SCV
        claims["sub"] = cfg.afv_sub
    return jwt.encode(claims, cfg.afv_private_key, algorithm="RS256")


def build_uui(cfg: Config) -> str:
    """Salesforce SIP UUI: hex of {"orgId","scrt2Domain","token"} (field is "token", not "jwt").
    Sent as `User-to-User: <hex>;encoding=hex`. Fresh RS256 JWT per call (iss only, same as the SIP pilot)."""
    now = int(time.time())
    claims = {"iss": cfg.afv_org_id, "iat": now - 5, "exp": now + cfg.sip_jwt_ttl}
    if cfg.afv_sub:
        claims["sub"] = cfg.afv_sub
    body = {"orgId": cfg.afv_org_id, "scrt2Domain": urlparse(cfg.afv_url).hostname,
            "token": jwt.encode(claims, cfg.afv_private_key, algorithm="RS256")}
    return json.dumps(body, separators=(", ", ": ")).encode().hex()


HANDOFF_MAX_HEADERS, HANDOFF_MAX_HEADER_BYTES, HANDOFF_MAX_TOTAL_BYTES = 10, 800, 4000


def build_handoff_params(outcome: dict, call_sid: str, prefix: str = "X-AFV-") -> str:
    """Exotel Connect custom_params ("k1=v1&k2=v2") carrying the Agentforce context to a SIP trunk.
    Values are URL-encoded (no raw & = CR LF); names are header-safe; Exotel limits are enforced."""
    status = outcome.get("status")
    if outcome.get("result") != "handoff" and status in (None, "", "Failure"):
        status = "BOT_FAILED"  # the human agent sees why the bot did not handle the call
    items = [("CallSid", call_sid), ("Session", outcome.get("voiceSessionId")),
             ("VoiceCallId", outcome.get("asaVoiceCallId")), ("Status", status),
             ("Reason", outcome.get("statusReason")), ("TraceId", outcome.get("traceId"))]
    for k, v in (outcome.get("callContextData") or {}).items():
        if k not in ("exotelCallSid", "exotelStreamSid"):  # our own echo; CallSid is already sent
            items.append(("Ctx-" + str(k), v))
    out, total = [], 0
    for name, value in items:
        if value in (None, "") or len(out) >= HANDOFF_MAX_HEADERS:
            continue
        name = prefix + re.sub(r"[^A-Za-z0-9-]", "-", str(name))[:48]
        value = quote(str(value) if not isinstance(value, (dict, list)) else json.dumps(value), safe="")
        pair = f"{name}={value}"
        if len(pair) > HANDOFF_MAX_HEADER_BYTES or total + len(pair) + 1 > HANDOFF_MAX_TOTAL_BYTES:
            continue
        out.append(pair)
        total += len(pair) + 1
    return "&".join(out)


# Failures that must never reach a human: the call was rejected on purpose (wrong/unknown Exotel account).
NO_FAILOVER_REASONS = {"EXOTEL_ACCOUNT_MISMATCH", "EXOTEL_ACCOUNT_NOT_ALLOWED"}


def route_for(outcome: dict, bot_failure_action: str = "human") -> tuple[int, str]:
    """Passthru decision: (HTTP code, route label). 200 -> Connect applet (human), 302 -> Hangup."""
    result = outcome.get("result")
    if result == "handoff":
        return 200, "handoff"
    if result in ("ended", "caller_hangup"):
        return 302, result
    if result == "error" and outcome.get("statusReason") in NO_FAILOVER_REASONS:
        return 302, "rejected"
    # error, still active past the wait, or no record at all (the bot never reached this bridge)
    if bot_failure_action == "human":
        return 200, "bot_failure"
    return 302, "bot_failure"


def parse_frame(raw) -> dict:
    msg = json.loads(raw)
    if not isinstance(msg, dict):
        raise ValueError("frame is not a JSON object")
    return msg


class CallLog(logging.LoggerAdapter):
    """Prefixes every line with [CallSid] and attaches call ids as structured fields (LOG_FORMAT=json)."""

    def process(self, msg, kwargs):
        kwargs["extra"] = {**self.extra, **kwargs.get("extra", {})}
        return f"[{self.extra['call']}] {msg}", kwargs


# --------------------------------------------------------------------------- Exotel playback

class ExotelPlayer:
    """Buffers agent audio (already in Exotel PCM) and sends Exotel-legal chunks:
    multiples of 320 bytes, at least 3200 bytes; flushes the tail after a short idle.
    A lock keeps chunks in order when the idle flush and new audio race."""

    MIN_CHUNK = 3200  # Exotel: at least 3200 bytes and a multiple of 320 per media message

    def __init__(self, call: "Call", rate: int, chunk_ms: int, tail_flush_ms: int = 50):
        self.call = call
        self.bytes_per_ms = rate * 2 // 1000
        size = max(3200, self.bytes_per_ms * chunk_ms)
        self.chunk = -(-size // 320) * 320
        self.min_tail = self.MIN_CHUNK
        self.idle_flush_seconds = max(tail_flush_ms, 5) / 1000
        self.buf = bytearray()
        self.idle_task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.chunk_no = 0
        self.sent_ms = 0

    async def add(self, pcm: bytes) -> None:
        self.buf.extend(pcm)
        async with self.lock:
            # Send every whole 320-byte block now, in ~chunk-sized pieces; a short remainder joins the last piece
            # (still far under Exotel's 100 KB) so the end of a Salesforce frame is never held back. Only a tail
            # under 3200 B with nothing before it, or the <320 B left-over, waits for the tail flush.
            whole = len(self.buf) // 320 * 320
            while whole >= self.MIN_CHUNK:
                size = whole if whole < self.chunk + self.MIN_CHUNK else self.chunk
                data = bytes(self.buf[:size])
                del self.buf[:size]
                whole -= size
                await self._send(data)
        self._arm_idle_flush()

    async def flush(self) -> None:
        self._cancel_idle()
        async with self.lock:
            if not self.buf:
                return
            size = max(self.min_tail, -(-len(self.buf) // 320) * 320)
            data = bytes(self.buf) + b"\x00" * (size - len(self.buf))
            self.buf.clear()
            await self._send(data)

    def clear(self) -> None:
        self._cancel_idle()
        self.buf.clear()

    def _arm_idle_flush(self) -> None:
        self._cancel_idle()
        if self.buf:
            self.idle_task = asyncio.create_task(self._idle_flush())

    def _cancel_idle(self) -> None:
        if self.idle_task and not self.idle_task.done() and self.idle_task is not asyncio.current_task():
            self.idle_task.cancel()
        self.idle_task = None

    async def _idle_flush(self) -> None:
        try:
            await asyncio.sleep(self.idle_flush_seconds)
            self.idle_task = None
            await self.flush()
        except asyncio.CancelledError:
            pass
        except Exception:  # never let a background flush die silently
            self.call.log.exception("idle flush failed")

    async def _send(self, data: bytes) -> None:
        self.chunk_no += 1
        self.call.on_agent_audio_out(data)
        await self.call.exotel_send({
            "event": "media",
            "sequence_number": self.call.next_exo_seq(),
            "stream_sid": self.call.stream_sid,
            "media": {
                "chunk": str(self.chunk_no),
                "timestamp": str(self.sent_ms),
                "payload": base64.b64encode(data).decode(),
            },
        })
        self.sent_ms += len(data) // self.bytes_per_ms
        self.call.stats["agent_bytes_to_exotel"] += len(data)


# --------------------------------------------------------------------------- one call

class Call:
    MAX_BAD_FRAME_LOGS = 5

    def __init__(self, server: "Serializer", exo_ws, query: dict, url_account: str | None = None):
        self.srv = server
        self.cfg = server.cfg
        self.exo = exo_ws
        self.query = query
        self.url_account = url_account
        self.afv = None
        self.call_sid = "unknown"
        self.stream_sid = ""
        self.account_sid = ""
        self.voice_session_id = ""
        self.start_msg: dict = {}
        self.audio: AudioPath | None = None
        self.player: ExotelPlayer | None = None
        self.log = CallLog(log, {"call": "pending"})
        self.afv_ready = asyncio.Event()
        self.end_mark_played = asyncio.Event()
        self.pending: deque = deque()  # ("media", bytes) | ("dtmf", dict) captured during AFV setup
        self.pending_bytes = 0
        self.outstanding_marks: list[str] = []
        self.caller_ended = False
        self.server_ended = False
        self.last_turn = None
        self.afv_seq = 0
        self.exo_seq = 0
        self.bad_frames = 0
        self.t_start = time.monotonic()
        self.outcome = {"result": "error", "status": None, "statusReason": "NOT_STARTED"}
        self.metrics: Metrics = server.metrics
        self.trace = CallTrace()
        self.recorder: AudioRecorder | None = None
        self.from_number = self.to_number = ""
        self.stats = {"caller_frames": 0, "caller_bytes_to_afv": 0, "agent_frames": 0,
                      "agent_bytes_to_exotel": 0, "dtmf": 0, "clears": 0, "marks": 0, "bad_frames": 0}

    # ---- sending

    def next_exo_seq(self) -> str:
        # Exotel (streamix) decodes bot frames into a Go struct with string fields: a JSON number here
        # fails ReadJSON, which Exotel treats as a bot disconnect and ends the stream (seen live 8 Dec).
        self.exo_seq += 1
        return str(self.exo_seq)

    def next_afv_seq(self) -> str:
        self.afv_seq += 1
        return str(self.afv_seq)

    async def exotel_send(self, msg: dict) -> None:
        try:
            await self.exo.send(json.dumps(msg))
        except ConnectionClosed:
            self.metrics.inc("afv_send_dropped_total", side="exotel")

    async def afv_send(self, msg: dict) -> None:
        if self.afv is None:
            return
        try:
            await self.afv.send(json.dumps(msg))
        except ConnectionClosed:
            self.metrics.inc("afv_send_dropped_total", side="afv")

    # ---- observability hooks

    def ev(self, direction: str, event: str, detail: str = "") -> None:
        """Count a control event, add it to the call timeline and the debug log."""
        self.metrics.inc("afv_events_total", direction=direction, event=event)
        self.trace.add(f"{direction}:{event}", detail)
        self.log.debug("%s %s %s", direction, event, detail)

    def bad_frame(self, side: str, exc: Exception) -> None:
        """A malformed frame is dropped; the call carries on."""
        self.bad_frames += 1
        self.stats["bad_frames"] += 1
        self.metrics.inc("afv_bad_frames_total", side=side)
        if self.bad_frames <= self.MAX_BAD_FRAME_LOGS:
            self.log.warning("malformed frame from %s dropped: %s: %s", side, type(exc).__name__, str(exc)[:200])

    def on_agent_audio_out(self, data: bytes) -> None:
        if self.trace.first("first_agent_audio_to_exotel"):
            self.log.info("first agent audio to Exotel at +%dms", self.trace.firsts["first_agent_audio_to_exotel"])
        self.metrics.inc("afv_audio_bytes_total", len(data), direction="agent_to_exotel")
        if self.recorder:
            self.recorder.write("agent", data)

    def snapshot(self) -> dict:
        return {"callSid": self.call_sid, "voiceSessionId": self.voice_session_id,
                "from": mask_number(self.from_number, self.cfg.mask_numbers),
                "to": mask_number(self.to_number, self.cfg.mask_numbers),
                "ageSec": int(time.monotonic() - self.t_start),
                "state": self.outcome.get("result"), "stats": dict(self.stats)}

    def finish_observability(self) -> None:
        f = self.trace.firsts

        def span(end, begin):
            return f[end] - f.get(begin, 0) if end in f else None

        lat = {"afvHandshake": span("afv_handshake_ok", "afv_connecting"),
               "afvInitiate": span("afv_initiate_ok", "afv_handshake_ok"),
               "setup": span("afv_session_ready", "exotel_start"),
               "firstAgentAudio": span("first_agent_audio_to_exotel", "exotel_start")}
        self.outcome["latencyMs"] = lat
        for key, metric in (("afvHandshake", "afv_handshake_seconds"), ("afvInitiate", "afv_initiate_seconds"),
                            ("setup", "afv_setup_seconds"), ("firstAgentAudio", "afv_first_agent_audio_seconds")):
            if lat[key] is not None:
                self.metrics.observe(metric, lat[key] / 1000)
        self.metrics.observe("afv_call_duration_seconds", self.outcome["durationSec"])
        self.metrics.inc("afv_calls_total", result=self.outcome.get("result"),
                         reason=self.outcome.get("statusReason") or self.outcome.get("status") or "none")
        if self.recorder:
            self.recorder.close()
            self.outcome["recording"] = self.recorder.dir
        self.trace.add("call_end", self.outcome.get("result", ""))
        self.outcome["timeline"] = self.trace.timeline()

    async def send_afv_media(self, data: bytes) -> None:
        self.stats["caller_bytes_to_afv"] += len(data)
        self.metrics.inc("afv_audio_bytes_total", len(data), direction="caller_to_afv")
        await self.afv_send({"event": "media", "sequenceNumber": self.next_afv_seq(),
                             "media": {"payload": base64.b64encode(data).decode()}})

    async def send_afv_dtmf(self, dtmf: dict) -> None:
        await self.afv_send({"event": "dtmf", "sequenceNumber": self.next_afv_seq(), "dtmf": dtmf})

    # ---- lifecycle

    async def run(self) -> None:
        exo_task = afv_task = None
        try:
            if not await self.read_exotel_start():
                return
            self.metrics.inc("afv_calls_started_total")
            exo_task = asyncio.create_task(self.exotel_reader())
            if not await self.open_afv():
                await self.close_exotel()
                return
            if self.caller_ended:  # caller hung up while AFV was being set up
                self.set_outcome("caller_hangup", None, "EXOTEL_STOP_DURING_SETUP")
                await self.afv_send({"event": "stop"})
                return
            while self.pending:  # replay caller audio / DTMF captured during AFV setup, then go live
                kind, item = self.pending.popleft()
                if kind == "media":
                    await self.send_afv_media(item)
                else:
                    await self.send_afv_dtmf(item)
            self.pending_bytes = 0
            self.afv_ready.set()
            afv_task = asyncio.create_task(self.afv_reader())
            remaining = max(1.0, self.cfg.max_call_seconds - (time.monotonic() - self.t_start))
            done, _ = await asyncio.wait({exo_task, afv_task}, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:  # safety net against calls that never end (Salesforce caps at 115 min)
                self.log.warning("max call duration %ss reached, ending call", self.cfg.max_call_seconds)
                self.set_outcome("ended", None, "MAX_CALL_DURATION")
                await self.afv_send({"event": "stop"})
                await self.close_exotel()
            await asyncio.wait({exo_task, afv_task}, timeout=self.cfg.drain_seconds + 5)
        except Exception:
            self.log.exception("unexpected error")
            self.set_outcome("error", None, "SERIALIZER_ERROR")
            self.metrics.inc("afv_internal_errors_total", where="call_run")
        finally:
            for task in (exo_task, afv_task):
                if task and not task.done():
                    task.cancel()
            for task in (exo_task, afv_task):
                if task and task.done() and not task.cancelled() and task.exception():
                    self.log.error("reader task failed: %r", task.exception())
                    self.metrics.inc("afv_internal_errors_total", where="reader_task")
            if self.player:
                self.player.clear()
            await self.close_afv()
            await self.close_exotel()
            self.outcome["durationSec"] = round(time.monotonic() - self.t_start, 1)
            self.finish_observability()
            await self.srv.store_final_outcome(self)
            summary = {k: v for k, v in self.outcome.items() if k != "timeline"}
            self.log.info("call finished: %s stats=%s", json.dumps(summary), self.stats)

    async def read_exotel_start(self) -> bool:
        async def _wait_start():
            async for raw in self.exo:
                try:
                    msg = parse_frame(raw)
                except FRAME_ERRORS as exc:
                    self.bad_frame("exotel", exc)
                    continue
                ev = msg.get("event")
                if ev == "start":
                    return msg
                if ev == "stop":
                    return None
                # "connected" and anything else before start is ignored
            return None

        try:
            msg = await asyncio.wait_for(_wait_start(), self.cfg.start_timeout)
        except (asyncio.TimeoutError, ConnectionClosed):
            msg = None
        if not msg:
            self.log.warning("no Exotel start event within %ss; closing", self.cfg.start_timeout)
            self.metrics.inc("afv_exotel_rejected_total", reason="no_start")
            return False
        self.trace.first("exotel_start")

        start = msg.get("start") if isinstance(msg.get("start"), dict) else {}
        self.call_sid = safe_id(start.get("call_sid") or msg.get("call_sid"), f"nocallsid-{uuid.uuid4().hex[:8]}")
        self.stream_sid = safe_id(start.get("stream_sid") or msg.get("stream_sid"))
        self.account_sid = safe_id(start.get("account_sid"))
        self.log = CallLog(log, {"call": self.call_sid, "accountSid": self.account_sid, "streamSid": self.stream_sid})
        self.start_msg = start
        self.from_number, self.to_number = str(start.get("from", ""))[:32], str(start.get("to", ""))[:32]

        if self.url_account:
            if self.account_sid and self.account_sid != self.url_account:
                self.log.warning("rejecting call: account_sid %r in start does not match URL account %r",
                                 self.account_sid, self.url_account)
                self.set_outcome("error", None, "EXOTEL_ACCOUNT_MISMATCH")
                self.metrics.inc("afv_exotel_rejected_total", reason="account_mismatch")
                return False
            self.account_sid = self.account_sid or self.url_account
        if self.cfg.allowed_accounts and self.account_sid not in self.cfg.allowed_accounts:
            self.log.warning("rejecting call: account_sid %r not allowed", self.account_sid)
            self.set_outcome("error", None, "EXOTEL_ACCOUNT_NOT_ALLOWED")
            self.metrics.inc("afv_exotel_rejected_total", reason="account_not_allowed")
            return False

        rate = self.query.get("sample-rate") or (start.get("media_format") or {}).get("sample_rate")
        try:
            rate = int(rate) if rate else self.cfg.exotel_default_rate
            self.audio = AudioPath(rate, self.cfg.afv_encoding)
        except (ValueError, TypeError) as exc:
            self.log.error("audio format mismatch: %s", exc)
            self.set_outcome("error", None, "AUDIO_FORMAT_MISMATCH")
            self.metrics.inc("afv_exotel_rejected_total", reason="audio_format_mismatch")
            return False
        self.player = ExotelPlayer(self, rate, self.cfg.exotel_out_chunk_ms, self.cfg.exotel_tail_flush_ms)
        if self.cfg.record_audio_dir:
            self.recorder = AudioRecorder(self.cfg.record_audio_dir, self.call_sid, rate)
        self.log.info("Exotel start: from=%s to=%s stream=%s rate=%s afv=%s custom=%s",
                      mask_number(self.from_number, self.cfg.mask_numbers), self.to_number, self.stream_sid,
                      rate, self.audio.afv_encoding, list((start.get("custom_parameters") or {}).keys()))
        return True

    async def open_afv(self) -> bool:
        start = self.start_msg
        to_addr = self.cfg.afv_to_address or to_e164(start.get("to", ""), self.cfg.country_code)
        from_addr = self.cfg.afv_from_scheme + (to_e164(start.get("from", ""), self.cfg.country_code) or "+0")
        t0 = time.monotonic()
        deadline = t0 + self.cfg.afv_setup_deadline
        self.trace.first("afv_connecting")
        attempt = 0
        while True:
            self.trace_id = str(uuid.uuid4())  # x-client-trace-id: random per connection attempt
            self.outcome["traceId"] = self.trace_id
            headers = {  # fresh JWT per attempt
                "Authorization": f"Bearer {mint_jwt(self.cfg)}",
                "To-Address": to_addr,
                "From-Address": from_addr,
                "Client-Id": self.cfg.afv_client_id,
                "x-client-trace-id": self.trace_id,  # tracing only; Salesforce can find the session by it
            }
            timeout = max(0.5, min(self.cfg.afv_connect_timeout, deadline - time.monotonic()))
            try:
                self.afv = await ws_connect(
                    self.cfg.afv_url, additional_headers=headers, open_timeout=timeout,
                    max_size=1 << 20, compression=None,
                    ping_interval=self.cfg.afv_ping_interval, ping_timeout=self.cfg.afv_ping_interval)
                self.metrics.inc("afv_handshakes_total", code="101")
                break
            except InvalidStatus as exc:
                code = exc.response.status_code
                self.metrics.inc("afv_handshakes_total", code=str(code))
                backoff = 0.5 * (attempt + 1)
                if code >= 500 and attempt < self.cfg.afv_5xx_retries and time.monotonic() + backoff < deadline:
                    attempt += 1  # guide: retry 5xx with backoff, within the setup deadline
                    self.log.warning("AFV handshake HTTP %s, retry %d in %.1fs", code, attempt, backoff)
                    await asyncio.sleep(backoff)
                    continue
                # guide: 401 = fix config, never retry
                self.log.error("AFV handshake rejected: HTTP %s (401 = JWT/To-Address/cert, 404 = feature not "
                               "enabled or wrong URL) To=%s From=%s trace=%s", code, to_addr,
                               mask_number(from_addr, self.cfg.mask_numbers), self.trace_id)
                self.set_outcome("error", None, f"AFV_HANDSHAKE_HTTP_{code}")
                return False
            except (OSError, asyncio.TimeoutError, ConnectionClosed, InvalidHandshake) as exc:
                self.metrics.inc("afv_handshakes_total", code="connect_error")
                self.log.error("AFV connect failed: %r", exc)
                self.set_outcome("error", None, "AFV_CONNECT_FAILED")
                return False
        self.trace.first("afv_handshake_ok")
        self.log.info("AFV handshake ok in %dms trace=%s", (time.monotonic() - t0) * 1000, self.trace_id)

        context = {str(k)[:64]: str(v)[:256] for k, v in (start.get("custom_parameters") or {}).items()}
        context.update({"exotelCallSid": self.call_sid, "exotelStreamSid": self.stream_sid})
        await self.afv_send({"event": "initiate", "mediaFormat": self.audio.afv_format,
                             "callId": self.call_sid, "callContextData": context})
        try:
            resp = await asyncio.wait_for(self._await_afv_event("initiate_response"), self.cfg.afv_initiate_timeout)
        except (asyncio.TimeoutError, ConnectionClosed):
            resp = None
        if resp and resp.get("event") == "disconnect":
            self.log.error("AFV disconnected during initiate: %s %s", resp.get("status"), resp.get("statusReason"))
            self.set_outcome("error", resp.get("status"), resp.get("statusReason") or "AFV_DISCONNECT_DURING_INITIATE")
            return False
        if not resp:
            code = self.afv.close_code if self.afv else None
            self.log.error("no initiate_response from AFV within %ss (close code %s)",
                           self.cfg.afv_initiate_timeout, code)
            self.set_outcome("error", None, "AFV_NO_INITIATE_RESPONSE")
            return False
        self.trace.first("afv_initiate_ok")
        self.voice_session_id = safe_id(resp.get("voiceSessionId"))
        self.outcome["voiceSessionId"] = self.voice_session_id
        self.log = CallLog(log, {**self.log.extra, "voiceSessionId": self.voice_session_id})
        if resp.get("status") != "Success":
            hint = ""
            if self.audio.afv_format not in AFV_FORMATS.values():
                hint = (f" (Salesforce accepts only pcm16/24000 and audio/x-mulaw/8000; this call declared "
                        f"{self.audio.afv_format}: use ?sample-rate=24000 or 8000)")
            self.log.error("AFV initiate failed: %s %s%s", resp.get("status"), resp.get("statusReason"), hint)
            self.set_outcome("error", resp.get("status"), resp.get("statusReason"))
            return False

        await self.afv_send({"event": "connected"})
        await self.afv_send({"event": "start", "start": {"streamSid": self.stream_sid or self.call_sid,
                                                         "mediaFormat": self.audio.afv_format}})
        self.outcome.update({"result": "active", "statusReason": None})
        self.trace.first("afv_session_ready")
        setup_ms = self.trace.firsts["afv_session_ready"] - self.trace.firsts["exotel_start"]
        self.log.info("AFV session up: voiceSessionId=%s afv=%dms total setup=%dms",
                      self.voice_session_id, (time.monotonic() - t0) * 1000, setup_ms)
        if setup_ms > self.cfg.slow_setup_warn_ms:
            self.log.warning("SLOW SETUP: %dms from Exotel start to AFV ready (caller hears silence)", setup_ms)
            self.metrics.inc("afv_slow_setups_total")
        return True

    async def _await_afv_event(self, name: str):
        async for raw in self.afv:
            try:
                msg = parse_frame(raw)
            except FRAME_ERRORS as exc:
                self.bad_frame("afv", exc)
                continue
            if msg.get("event") in (name, "disconnect"):
                return msg
            self.log.debug("AFV event before %s ignored: %s", name, msg.get("event"))
        return None

    # ---- Exotel -> AFV

    async def exotel_reader(self) -> None:
        reason = "EXOTEL_STOP"
        try:
            while True:
                try:  # no frame at all for this long = Exotel side is dead (media normally flows 50x/s)
                    raw = await asyncio.wait_for(self.exo.recv(), self.cfg.exotel_idle_timeout)
                except asyncio.TimeoutError:
                    self.log.warning("no frames from Exotel for %ss, treating as hangup", self.cfg.exotel_idle_timeout)
                    self.metrics.inc("afv_exotel_idle_timeouts_total")
                    reason = "EXOTEL_IDLE_TIMEOUT"
                    break
                try:
                    msg = parse_frame(raw)
                    if await self.handle_exotel(msg):
                        break
                except FRAME_ERRORS as exc:
                    self.bad_frame("exotel", exc)
        except ConnectionClosed:
            reason = "EXOTEL_SOCKET_CLOSED"
        if not self.server_ended:
            await self.caller_hangup(reason)

    async def handle_exotel(self, msg: dict) -> bool:
        """Handle one Exotel frame. Returns True when the caller hung up."""
        ev = msg.get("event")
        if ev == "media":
            self.stats["caller_frames"] += 1
            pcm = base64.b64decode((msg.get("media") or {}).get("payload") or "", validate=True)
            self.trace.first("first_caller_audio")
            if self.recorder:
                self.recorder.write("caller", pcm)
            data = self.audio.to_afv(pcm)
            if self.afv_ready.is_set():
                await self.send_afv_media(data)
            else:
                self._buffer_caller(data)
        elif ev == "dtmf":
            dtmf = msg.get("dtmf") or {}
            digit = str(dtmf.get("digit", ""))[:1]
            out = {"digit": digit}
            try:
                out["duration"] = int(float(dtmf.get("duration")))
            except (TypeError, ValueError):
                pass
            self.stats["dtmf"] += 1
            self.ev("exotel_to_afv", "dtmf", digit)
            self.log.info("DTMF %s -> AFV", digit)
            if self.afv_ready.is_set():
                await self.send_afv_dtmf(out)
            else:  # keep reading (a stop may follow); replayed in order once AFV is up
                self.pending.append(("dtmf", out))
        elif ev == "mark":
            name = str((msg.get("mark") or {}).get("name", ""))[:128]
            self.ev("exotel_to_afv", "mark", name)
            if name == END_MARK:
                self.end_mark_played.set()
            elif name in self.outstanding_marks:
                self.outstanding_marks.remove(name)
                await self.send_afv_mark(name)
        elif ev == "stop":
            reason = (msg.get("stop") or {}).get("reason")
            self.ev("exotel_to_afv", "stop", str(reason)[:64])
            self.log.info("Exotel stop (%s)", reason)
            return True
        elif ev != "connected":
            self.ev("exotel_to_afv", "unknown", str(ev)[:64])
        return False

    def _buffer_caller(self, data: bytes) -> None:
        self.pending.append(("media", data))
        self.pending_bytes += len(data)
        bytes_per_sec = self.audio.afv_bytes_per_sec
        limit = self.cfg.prebuffer_seconds * bytes_per_sec
        while self.pending_bytes > limit:  # drop the oldest audio, keep DTMF
            for i, (kind, item) in enumerate(self.pending):
                if kind == "media":
                    del self.pending[i]
                    self.pending_bytes -= len(item)
                    self.metrics.inc("afv_prebuffer_dropped_bytes_total", len(item))
                    break
            else:
                break

    async def send_afv_mark(self, name: str) -> None:
        await self.afv_send({"event": "mark", "sequenceNumber": self.next_afv_seq(),
                             "streamSid": self.stream_sid or self.call_sid, "mark": {"name": name}})

    async def caller_hangup(self, reason: str = "EXOTEL_STOP") -> None:
        self.caller_ended = True
        if self.outcome.get("result") == "active":
            self.set_outcome("caller_hangup", None, reason)
        await self.srv.publish_outcome(self)
        if self.afv is not None and not self.server_ended:
            self.log.info("caller hung up (%s) -> AFV stop", reason)
            await self.afv_send({"event": "stop"})
            await self.close_afv()

    # ---- AFV -> Exotel

    async def afv_reader(self) -> None:
        try:
            async for raw in self.afv:
                try:
                    msg = parse_frame(raw)
                    if await self.handle_afv(msg):
                        break
                except FRAME_ERRORS as exc:
                    self.bad_frame("afv", exc)
        except ConnectionClosed:
            pass

        if self.server_ended:
            await self.drain_and_close_exotel()
        elif not self.caller_ended:
            code = self.afv.close_code if self.afv else None
            self.log.error("AFV socket closed without disconnect (close code %s)", code)
            self.set_outcome("error", None, f"AFV_CLOSED_{code}")
            await self.close_exotel()

    async def handle_afv(self, msg: dict) -> bool:
        """Handle one AFV frame. Returns True after a disconnect."""
        ev = msg.get("event")
        if ev == "media":
            self.stats["agent_frames"] += 1
            media = msg.get("media") or {}
            audio = base64.b64decode(media.get("payload") or "", validate=True)
            turn = media.get("turnId")
            if turn and turn != self.last_turn:
                self.last_turn = turn
                self.trace.add("agent_turn", str(turn)[:64])
            self.trace.first("first_agent_audio_from_afv")
            await self.player.add(self.audio.to_exotel(audio))
        elif ev == "clear":
            self.stats["clears"] += 1
            self.ev("afv_to_exotel", "clear")
            self.player.clear()
            await self.exotel_send({"event": "clear", "stream_sid": self.stream_sid})
            cut, self.outstanding_marks = self.outstanding_marks, []
            for name in cut:  # tell AFV these segments were cut off
                await self.send_afv_mark(name)
            self.log.info("barge-in: cleared Exotel playback, returned %d marks", len(cut))
        elif ev == "mark":
            name = str((msg.get("mark") or {}).get("name", ""))[:128]
            self.stats["marks"] += 1
            self.ev("afv_to_exotel", "mark", name)
            await self.player.flush()
            if len(self.outstanding_marks) < 1000:
                self.outstanding_marks.append(name)
            await self.exotel_send({"event": "mark", "sequence_number": self.next_exo_seq(),
                                    "stream_sid": self.stream_sid, "mark": {"name": name}})
        elif ev == "disconnect":
            self.server_ended = True
            status, reason = msg.get("status"), msg.get("statusReason")
            self.ev("afv_to_exotel", "disconnect", f"{status} {reason}")
            handoff = status == "HANDOFF" or reason == "REASON_CALL_ESCALATED"
            self.set_outcome("handoff" if handoff else "ended", status, reason)
            self.outcome["asaVoiceCallId"] = msg.get("asaVoiceCallId")
            self.outcome["callContextData"] = msg.get("callContextData") or {}
            self.log.info("AFV disconnect: %s %s", status, reason)
            return True
        else:
            self.ev("afv_to_exotel", "unknown", str(ev)[:64])
        return False

    async def drain_and_close_exotel(self) -> None:
        """Let the agent's last words play, then close Exotel so the flow moves to the next applet."""
        await self.player.flush()
        await self.exotel_send({"event": "mark", "sequence_number": self.next_exo_seq(),
                                "stream_sid": self.stream_sid, "mark": {"name": END_MARK}})
        try:
            await asyncio.wait_for(self.end_mark_played.wait(), self.cfg.drain_seconds)
        except asyncio.TimeoutError:
            self.log.warning("agent audio drain timed out after %ss", self.cfg.drain_seconds)
            self.metrics.inc("afv_drain_timeouts_total")
        await self.close_exotel()

    # ---- misc

    def set_outcome(self, result: str, status, reason) -> None:
        self.outcome.update({"result": result, "status": status, "statusReason": reason})

    async def close_afv(self) -> None:
        if self.afv is not None:
            try:
                await asyncio.wait_for(self.afv.close(), 3)
            except (asyncio.TimeoutError, OSError, ConnectionClosed):
                pass

    async def close_exotel(self) -> None:
        # Publish the result BEFORE closing: Exotel calls /passthru the moment this socket closes.
        await self.srv.publish_outcome(self)
        try:
            await asyncio.wait_for(self.exo.close(), 3)
        except (asyncio.TimeoutError, OSError, ConnectionClosed):
            pass


# --------------------------------------------------------------------------- server

class Serializer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.active = 0
        self.draining = False
        self.metrics = Metrics()
        self.process = ProcessStats()
        self.store = make_outcome_store(cfg, self.metrics)
        self.live: dict[int, Call] = {}
        self.recent: deque = deque(maxlen=100)
        self.calls_log = logging.getLogger("afv-serializer.calls")
        self.bg_tasks: set[asyncio.Task] = set()  # outcome webhooks in flight (kept referenced)

    # ---- outcomes

    async def publish_outcome(self, call: Call) -> None:
        """Early, small record so /passthru can answer as soon as Exotel moves on."""
        if call.call_sid in ("unknown", ""):
            return
        result = call.outcome.get("result")
        if result == "active":
            return
        await self.store.put(call.call_sid, {k: call.outcome.get(k) for k in
                                             ("result", "status", "statusReason", "voiceSessionId",
                                              "asaVoiceCallId", "callContextData", "traceId")})

    async def store_final_outcome(self, call: Call) -> None:
        outcome = dict(call.outcome, callSid=call.call_sid, accountSid=call.account_sid,
                       recordedAt=int(time.time()), stats=dict(call.stats),
                       startedAt=int(call.trace.wall_start),
                       to=call.to_number, **{"from": mask_number(call.from_number, self.cfg.mask_numbers)})
        if call.call_sid not in ("unknown", ""):
            await self.store.put(call.call_sid, outcome)
        self.recent.appendleft(outcome)
        self.calls_log.info(json.dumps(outcome))
        if self.cfg.outcome_webhook_url:
            task = asyncio.create_task(self._post_outcome(outcome))
            self.bg_tasks.add(task)
            task.add_done_callback(self.bg_tasks.discard)

    async def _post_outcome(self, outcome: dict) -> None:
        """Deliver the call outcome (with Salesforce context) to OUTCOME_WEBHOOK_URL; 3 tries, off the audio path."""
        body = json.dumps(outcome).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "afv-serializer"}
        if self.cfg.outcome_webhook_token:
            headers["Authorization"] = f"Bearer {self.cfg.outcome_webhook_token}"

        def post():
            req = urllib.request.Request(self.cfg.outcome_webhook_url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=3) as resp:  # nosec B310: scheme checked in Config.validate
                return resp.status

        sid = safe_id(outcome.get("callSid"), "no-CallSid")
        for attempt in range(3):
            try:
                status = await asyncio.to_thread(post)
                self.metrics.inc("afv_outcome_webhook_total", result="ok")
                log.info("[%s] outcome webhook -> HTTP %s", sid, status)
                return
            except (OSError, ValueError) as exc:
                log.warning("[%s] outcome webhook attempt %d failed: %r", sid, attempt + 1, exc)
                await asyncio.sleep(0.5 * 2 ** attempt)
        self.metrics.inc("afv_outcome_webhook_total", result="failed")

    # ---- HTTP

    @staticmethod
    def _reply(conn, status: int, body: str, ctype: str = "text/plain"):
        resp = conn.respond(status, body)
        resp.headers = Headers([("Content-Type", ctype), ("Content-Length", str(len(resp.body))),
                                ("Cache-Control", "no-store")])
        return resp

    def _json(self, conn, status: int, body: dict):
        return self._reply(conn, status, json.dumps(body) + "\n", "application/json")

    def _authorized(self, request, qs: dict) -> bool:
        if not self.cfg.admin_token:
            return True
        auth = request.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else qs.get("token", "")
        return hmac.compare_digest(token.encode(), self.cfg.admin_token.encode())

    def exotel_route(self, path: str):
        """'/exotel' -> (True, None); '/<account_sid>/exotel' -> (True, account_sid); else (False, None)."""
        if path == self.cfg.exotel_path:
            return True, None
        m = re.fullmatch(r"/([A-Za-z0-9_-]{1,64})" + re.escape(self.cfg.exotel_path), path)
        return (True, m.group(1)) if m else (False, None)

    async def process_request(self, conn, request):
        url = urlparse(request.path)
        qs = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        is_exotel, url_account = self.exotel_route(path)
        if is_exotel:
            # Account checks happen here, before the WebSocket upgrade: unknown accounts cost nothing.
            if self.cfg.require_account_in_path and not url_account:
                self.metrics.inc("afv_exotel_rejected_total", reason="account_missing_in_url")
                log.warning("rejecting Exotel connection: no account in URL (REQUIRE_ACCOUNT_IN_PATH)")
                return self._reply(conn, 403, "forbidden\n")
            if url_account and self.cfg.allowed_accounts and url_account not in self.cfg.allowed_accounts:
                self.metrics.inc("afv_exotel_rejected_total", reason="account_not_allowed")
                log.warning("rejecting Exotel connection: URL account %r not allowed", url_account)
                return self._reply(conn, 403, "forbidden\n")
            if self.draining or self.active >= self.cfg.max_calls:
                reason = "draining" if self.draining else "max_calls"
                log.warning("rejecting Exotel connection (%s): %d active calls", reason, self.active)
                self.metrics.inc("afv_exotel_rejected_total", reason=reason)
                return self._reply(conn, 503, "busy\n")
            return None  # continue the WebSocket handshake
        self.metrics.inc("afv_http_requests_total", path=path if path in (
            "/health", "/ready", "/passthru", "/sip-connect", "/connect", "/outcome", "/metrics", "/calls", "/dashboard") else "other")
        if path == "/health":
            return self._json(conn, 200, {"ok": True, "activeCalls": self.active, "draining": self.draining})
        if path == "/ready":
            ready = not self.draining and self.active < self.cfg.max_calls
            return self._json(conn, 200 if ready else 503, {"ready": ready, "activeCalls": self.active,
                                                            "draining": self.draining})
        if path == "/passthru":
            shown = {k: (mask_number(v, self.cfg.mask_numbers) if re.fullmatch(r"\+?\d{6,15}", v or "") else v[:120])
                     for k, v in qs.items()}
            log.info("[%s] Passthru query: %s", safe_id(qs.get("CallSid"), "no-CallSid"), json.dumps(shown))
            return await self._passthru(conn, safe_id(qs.get("CallSid")))
        if path == "/sip-connect":
            return self._sip_connect(conn, qs)
        if path == "/connect":
            return await self._handoff_connect(conn, qs)
        if path in ("/outcome", "/metrics", "/calls", "/dashboard") and not self._authorized(request, qs):
            self.metrics.inc("afv_http_unauthorized_total")
            return self._reply(conn, 401, "unauthorized\n")
        if path == "/metrics":
            self.refresh_gauges()
            return self._reply(conn, 200, self.metrics.render(), "text/plain; version=0.0.4")
        if path == "/calls":
            self.refresh_gauges()
            return self._json(conn, 200, {"metrics": self.metrics.snapshot(),
                                          "active": [c.snapshot() for c in self.live.values()],
                                          "recent": list(self.recent)})
        if path == "/dashboard":
            return self._reply(conn, 200, DASHBOARD_HTML, "text/html; charset=utf-8")
        if path == "/outcome":
            outcome = await self.store.get(safe_id(qs.get("CallSid")))
            return self._json(conn, 200, outcome) if outcome else self._json(conn, 404, {"error": "unknown CallSid"})
        log.warning("404 for unknown path %r (Exotel Voicebot URL must be %s or /<account_sid>%s)",
                    path[:200], self.cfg.exotel_path, self.cfg.exotel_path)
        return self._reply(conn, 404, "not found\n")

    def _sip_connect(self, conn, qs: dict):
        """Connect applet Dynamic URL: route the call to the SIP trunk with a fresh Salesforce UUI header."""
        sid = safe_id(qs.get("CallSid"), "no-CallSid")
        trunk = safe_id(qs.get("trunk")) or self.cfg.sip_trunk_sid
        if not trunk:
            log.error("[%s] /sip-connect: SIP_TRUNK_SID not set", sid)
            self.metrics.inc("afv_sip_connect_total", result="no_trunk")
            return self._json(conn, 500, {"error": "SIP_TRUNK_SID not set"})
        uui = build_uui(self.cfg)
        header = f"{uui};encoding=hex"
        reply = {"fetch_after_attempt": False, "destination": {"trunk": trunk},
                 "custom_params": f"{self.cfg.sip_uui_header}={header}",
                 "record": self.cfg.sip_record, "recording_channels": self.cfg.sip_recording_channels}
        log.info("[%s] /sip-connect from=%s to=%s -> trunk=%s %s len=%d (Exotel custom header limit ~800 bytes)",
                 sid, mask_number(qs.get("CallFrom", ""), self.cfg.mask_numbers), qs.get("CallTo", ""),
                 trunk, self.cfg.sip_uui_header, len(header))
        self.metrics.inc("afv_sip_connect_total", result="ok")
        return self._json(conn, 200, reply)

    async def _await_outcome(self, sid: str) -> dict:
        t0 = time.monotonic()
        outcome = await self.store.get(sid) if sid else None
        # The bridge may still be closing the call when Exotel asks: wait briefly for the final result.
        while sid and (not outcome or outcome.get("result") == "active") and \
                time.monotonic() - t0 < self.cfg.passthru_wait:
            await asyncio.sleep(0.1)
            outcome = await self.store.get(sid)
        return outcome or {}

    async def _handoff_connect(self, conn, qs: dict):
        """Connect applet Dynamic URL for the human handoff: where to dial, plus the Agentforce context
        (voiceSessionId, VoiceCall id, reason, callContextData) as custom SIP headers on trunk calls."""
        sid = safe_id(qs.get("CallSid"), "")
        outcome = await self._await_outcome(sid)
        if not outcome:
            outcome = {"result": "error", "statusReason": "NO_BOT_SESSION"}  # bot never reached this bridge
        # ?trunk=<sid> on the Connect applet URL overrides HANDOFF_TRUNK_SID (one serializer, many flows/trunks).
        trunk = qs.get("trunk", "").removeprefix("sip:")
        trunk = trunk if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", trunk) else self.cfg.handoff_trunk_sid
        if trunk:
            destination = {"trunk": trunk}
        elif self.cfg.handoff_numbers:
            destination = {"numbers": self.cfg.handoff_numbers}
        else:
            log.error("[%s] /connect: set HANDOFF_TRUNK_SID or HANDOFF_NUMBERS", sid or "no-CallSid")
            self.metrics.inc("afv_handoff_connect_total", result="no_destination")
            return self._json(conn, 500, {"error": "no handoff destination configured"})
        reply = {"fetch_after_attempt": False, "destination": destination, "record": self.cfg.handoff_record,
                 "recording_channels": "dual", "max_ringing_duration": self.cfg.handoff_max_ringing}
        if "trunk" in destination:  # Exotel sends custom_params as SIP headers only on trunk calls
            params = build_handoff_params(outcome, sid, self.cfg.handoff_header_prefix)
            if params:
                reply["custom_params"] = params
        if self.cfg.handoff_whisper and outcome.get("statusReason"):
            reply["start_call_playback"] = {"playback_to": "callee", "type": "text",
                                            "value": "Call transferred from the virtual agent."}
        self.metrics.inc("afv_handoff_connect_total", result=outcome.get("result") or "unknown")
        log.info("[%s] /connect -> %s, result=%s reason=%s, headers=%d B", sid or "no-CallSid", destination,
                 outcome.get("result"), outcome.get("statusReason"), len(reply.get("custom_params", "")))
        return self._json(conn, 200, reply)

    async def _passthru(self, conn, sid: str):
        t0 = time.monotonic()
        outcome = await self._await_outcome(sid)
        code, route = route_for(outcome, self.cfg.bot_failure_action)
        self.metrics.inc("afv_passthru_total", code=str(code), result=outcome.get("result") or "unknown")
        log.info("[%s] Passthru from Exotel -> HTTP %d route=%s (result=%s reason=%s, %dms)", sid or "no-CallSid",
                 code, route, outcome.get("result", "unknown"), outcome.get("statusReason"),
                 (time.monotonic() - t0) * 1000)
        if not outcome:
            log.warning("[%s] Passthru for unknown CallSid: the Voicebot never reached this bridge (down, wrong "
                        "URL, expired, or another instance without OUTCOME_REDIS_URL)", sid or "no-CallSid")
        return self._reply(conn, code, f"{route}\n")

    def refresh_gauges(self) -> None:
        self.metrics.set("afv_active_calls", self.active)
        self.metrics.set("afv_max_calls", self.cfg.max_calls)
        self.metrics.set("afv_draining", 1 if self.draining else 0)
        for name, value in self.process.read().items():
            self.metrics.set(name, value)

    # ---- WebSocket

    async def handle(self, ws) -> None:
        # Hard cap here too: process_request runs before handshakes complete, so a burst can pass it.
        if self.draining or self.active >= self.cfg.max_calls:
            self.metrics.inc("afv_exotel_rejected_total", reason="draining" if self.draining else "max_calls")
            await ws.close(1013, "busy")
            return
        url = urlparse(ws.request.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        peer = ws.request.headers.get("X-Forwarded-For") or (ws.remote_address or ("?",))[0]
        log.info("Exotel WebSocket connected: path=%s query=%s from=%s", url.path, url.query or "-", peer)
        call = Call(self, ws, query, self.exotel_route(url.path)[1])
        self.active += 1
        self.live[id(call)] = call
        self.metrics.set("afv_active_calls", self.active)
        try:
            await call.run()
        except Exception:
            log.exception("call handler crashed")
            self.metrics.inc("afv_internal_errors_total", where="handle")
        finally:
            self.active -= 1
            self.live.pop(id(call), None)
            self.metrics.set("afv_active_calls", self.active)

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        stop = loop.create_future()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))
        lag_task = start_loop_lag_monitor(self.metrics)
        async with ws_serve(self.handle, self.cfg.listen_host, self.cfg.listen_port,
                            process_request=self.process_request, max_size=1 << 20,
                            compression=None, ping_interval=None):
            log.info("AFV Serializer listening on %s:%s  Exotel path=%s  AFV=%s  encoding=%s  max_calls=%d  "
                     "outcomes=%s", self.cfg.listen_host, self.cfg.listen_port, self.cfg.exotel_path,
                     self.cfg.afv_url, self.cfg.afv_encoding, self.cfg.max_calls, self.store.kind)
            log.info("dashboard http://localhost:%s/dashboard  metrics /metrics  logs %s  recordings %s",
                     self.cfg.listen_port, self.cfg.log_dir, self.cfg.record_audio_dir or "off")
            await stop
            # Graceful drain: refuse new calls (/ready -> 503), let live calls finish, then exit.
            self.draining = True
            log.info("shutdown requested: draining %d active calls (max %ss)", self.active, self.cfg.shutdown_grace)
            t0 = time.monotonic()
            while self.active and time.monotonic() - t0 < self.cfg.shutdown_grace:
                await asyncio.sleep(0.5)
            if self.active:
                log.warning("shutdown grace over: dropping %d live calls", self.active)
            # Exotel calls /passthru right after each call ends: keep answering for a moment.
            await asyncio.sleep(self.cfg.passthru_wait + 1)
        lag_task.cancel()
        await self.store.close()
        log.info("shut down")


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    load_env_file(os.environ.get("AFV_SERIALIZER_ENV", os.path.join(here, ".env")))
    cfg = Config()
    listener = setup_logging(cfg.log_dir, cfg.log_level, cfg.log_format)
    try:
        cfg.validate()
        asyncio.run(Serializer(cfg).serve())
    finally:
        listener.stop()


if __name__ == "__main__":
    main()
