"""Logs, metrics, per-call traces and debug recordings for AFV Serializer.

No external services needed:
  logs/afv-serializer.log   rotating app log (text or JSON lines, LOG_FORMAT=json)
  logs/calls.jsonl          one JSON line per finished call: outcome, ids, latencies, timeline, stats
  GET /metrics              Prometheus text format (scrape it, or just curl it)
  GET /calls                active calls (live) + last 100 finished calls, JSON
  GET /dashboard            auto-refreshing HTML page over /metrics + /calls
  RECORD_AUDIO_DIR=…        optional per-call WAVs (caller.wav, agent.wav) for audio-quality debugging
"""
import asyncio
import json
import logging
import logging.handlers
import os
import queue
import re
import resource
import sys
import time
import wave

# --------------------------------------------------------------------------- logging


class JsonFormatter(logging.Formatter):
    def format(self, record):
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S") + f".{int(record.msecs):03d}",
               "level": record.levelname, "logger": record.name, "msg": record.getMessage()}
        for key in ("call", "voiceSessionId", "accountSid", "streamSid"):
            if hasattr(record, key):
                out[key] = getattr(record, key)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def setup_logging(log_dir: str, level: str, fmt: str) -> logging.handlers.QueueListener:
    """Console + rotating files, written by a background thread (QueueListener) so disk I/O never
    blocks the event loop that carries live audio. Returns the listener; stop() it on exit to flush."""
    os.makedirs(log_dir, exist_ok=True)
    formatter = JsonFormatter() if fmt == "json" else logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    app_file = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "afv-serializer.log"), maxBytes=20 << 20, backupCount=5)
    app_file.setFormatter(formatter)
    calls_file = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "calls.jsonl"), maxBytes=50 << 20, backupCount=5)
    calls_file.setFormatter(logging.Formatter("%(message)s"))
    calls_file.addFilter(lambda r: r.name == "afv-serializer.calls")

    class _AppOnly(logging.Filter):
        def filter(self, record):
            return record.name != "afv-serializer.calls"

    console.addFilter(_AppOnly())
    app_file.addFilter(_AppOnly())

    q: queue.Queue = queue.Queue(maxsize=100_000)

    class _DroppingQueueHandler(logging.handlers.QueueHandler):
        def enqueue(self, record):  # never block the event loop on a full log queue
            try:
                self.queue.put_nowait(record)
            except queue.Full:
                pass

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(_DroppingQueueHandler(q))
    logging.getLogger("websockets").setLevel(logging.WARNING)
    calls = logging.getLogger("afv-serializer.calls")
    calls.setLevel(logging.INFO)
    listener = logging.handlers.QueueListener(q, console, app_file, calls_file, respect_handler_level=True)
    listener.start()
    return listener


# --------------------------------------------------------------------------- metrics

LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10)
DURATION_BUCKETS = (5, 15, 30, 60, 120, 300, 600, 1800)


class Histogram:
    def __init__(self, buckets):
        self.buckets = buckets
        self.counts = [0] * len(buckets)
        self.total = 0
        self.sum = 0.0

    def observe(self, value: float) -> None:
        self.total += 1
        self.sum += value
        for i, edge in enumerate(self.buckets):
            if value <= edge:
                self.counts[i] += 1


_LABEL_OK = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")


def label_value(value) -> str:
    """Peer-controlled strings become label values: keep them short and safe, so a bad peer cannot
    blow up series cardinality or break the exposition format."""
    s = str(value)
    return s if _LABEL_OK.match(s) else "other"


class Metrics:
    HELP = {
        "afv_calls_started_total": ("counter", "Calls that reached a valid Exotel start"),
        "afv_calls_total": ("counter", "Finished calls by result and reason"),
        "afv_exotel_rejected_total": ("counter", "Exotel connections rejected before AFV was contacted"),
        "afv_handshakes_total": ("counter", "AFV WebSocket handshakes by HTTP status (101 = ok)"),
        "afv_events_total": ("counter", "Control events handled, by direction and event"),
        "afv_audio_bytes_total": ("counter", "Audio bytes moved, by direction"),
        "afv_bad_frames_total": ("counter", "Malformed frames dropped, by side"),
        "afv_send_dropped_total": ("counter", "Frames not sent because the socket was already closed"),
        "afv_prebuffer_dropped_bytes_total": ("counter", "Caller audio dropped because AFV setup was too slow"),
        "afv_exotel_idle_timeouts_total": ("counter", "Calls ended because Exotel stopped sending frames"),
        "afv_drain_timeouts_total": ("counter", "Agent's last audio did not finish playing in time"),
        "afv_slow_setups_total": ("counter", "Calls whose setup exceeded SLOW_SETUP_WARN_MS"),
        "afv_passthru_total": ("counter", "Passthru answers to Exotel, by HTTP code and result"),
        "afv_sip_connect_total": ("counter", "Connect applet Dynamic URL replies for the SIP path, by result"),
        "afv_handoff_connect_total": ("counter", "Connect applet Dynamic URL replies for human handoff, by call result"),
        "afv_outcome_webhook_total": ("counter", "Outcome webhook deliveries, by result"),
        "afv_outcome_store_errors_total": ("counter", "Outcome store (Redis) failures, by operation"),
        "afv_http_requests_total": ("counter", "HTTP requests by path"),
        "afv_http_unauthorized_total": ("counter", "Admin endpoint requests without a valid ADMIN_TOKEN"),
        "afv_internal_errors_total": ("counter", "Unexpected exceptions caught, by place"),
        "afv_active_calls": ("gauge", "Calls currently bridged"),
        "afv_max_calls": ("gauge", "MAX_CONCURRENT_CALLS"),
        "afv_draining": ("gauge", "1 while shutting down (no new calls)"),
        "afv_event_loop_lag_seconds": ("gauge", "Worst event-loop delay in the last 5 s (CPU saturation signal)"),
        "afv_process_resident_memory_bytes": ("gauge", "Peak resident memory of the process"),
        "afv_process_open_fds": ("gauge", "Open file descriptors (sockets)"),
        "afv_process_cpu_seconds_total": ("gauge", "CPU time used by the process"),
        "afv_uptime_seconds": ("gauge", "Seconds since the serializer started"),
        "afv_handshake_seconds": ("histogram", "AFV WebSocket connect + JWT handshake time"),
        "afv_initiate_seconds": ("histogram", "initiate -> initiate_response time"),
        "afv_setup_seconds": ("histogram", "Exotel start -> AFV session ready"),
        "afv_first_agent_audio_seconds": ("histogram", "Exotel start -> first agent audio sent to Exotel"),
        "afv_call_duration_seconds": ("histogram", "Call duration"),
    }

    def __init__(self):
        self.started = time.time()
        self.counters: dict[tuple, float] = {}
        self.gauges: dict[str, float] = {"afv_active_calls": 0}
        self.histograms = {name: Histogram(DURATION_BUCKETS if "duration" in name else LATENCY_BUCKETS)
                           for name, (kind, _) in self.HELP.items() if kind == "histogram"}

    def inc(self, name: str, value: float = 1, **labels) -> None:
        key = (name, tuple(sorted((k, label_value(v)) for k, v in labels.items())))
        self.counters[key] = self.counters.get(key, 0) + value

    def set(self, name: str, value: float) -> None:
        self.gauges[name] = value

    def observe(self, name: str, value: float) -> None:
        self.histograms[name].observe(value)

    def snapshot(self) -> dict:
        out = {"uptimeSeconds": int(time.time() - self.started), **self.gauges, "counters": {}}
        for (name, labels), value in sorted(self.counters.items()):
            label = ",".join(f"{k}={v}" for k, v in labels)
            out["counters"][f"{name}{{{label}}}" if label else name] = value
        out["latency"] = {name: {"count": h.total, "avg": round(h.sum / h.total, 3) if h.total else None}
                          for name, h in self.histograms.items()}
        return out

    def render(self) -> str:
        self.gauges["afv_uptime_seconds"] = round(time.time() - self.started)
        lines = []
        for name, (kind, help_text) in self.HELP.items():
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            if kind == "counter":
                for (cname, labels), value in sorted(self.counters.items()):
                    if cname == name:
                        label = ",".join(f'{k}="{v}"' for k, v in labels)
                        lines.append(f"{name}{{{label}}} {value:g}" if label else f"{name} {value:g}")
            elif kind == "gauge":
                lines.append(f"{name} {self.gauges.get(name, 0):g}")
            else:
                h = self.histograms[name]
                for edge, count in zip(h.buckets, h.counts):
                    lines.append(f'{name}_bucket{{le="{edge:g}"}} {count}')
                lines.append(f'{name}_bucket{{le="+Inf"}} {h.total}')
                lines.append(f"{name}_sum {h.sum:.6f}")
                lines.append(f"{name}_count {h.total}")
        return "\n".join(lines) + "\n"


class ProcessStats:
    """Process-level gauges without extra dependencies."""

    def read(self) -> dict:
        ru = resource.getrusage(resource.RUSAGE_SELF)
        rss = ru.ru_maxrss if sys.platform == "darwin" else ru.ru_maxrss * 1024
        try:
            fds = len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))
        except OSError:
            fds = -1
        return {"afv_process_resident_memory_bytes": rss, "afv_process_open_fds": fds,
                "afv_process_cpu_seconds_total": round(ru.ru_utime + ru.ru_stime, 3)}


def start_loop_lag_monitor(metrics: "Metrics", interval: float = 0.25, window: float = 5.0) -> asyncio.Task:
    """Event-loop lag is the first sign one process is CPU-saturated: audio frames start arriving late."""

    async def _run():
        worst, window_start = 0.0, time.monotonic()
        while True:
            t = time.monotonic()
            await asyncio.sleep(interval)
            worst = max(worst, time.monotonic() - t - interval)
            if time.monotonic() - window_start >= window:
                metrics.set("afv_event_loop_lag_seconds", round(worst, 4))
                if worst > 0.1:
                    logging.getLogger("afv-serializer").warning("event loop lag %.0fms: process is overloaded",
                                                                worst * 1000)
                worst, window_start = 0.0, time.monotonic()

    return asyncio.create_task(_run())


# --------------------------------------------------------------------------- per-call trace


class CallTrace:
    """Timeline of milestones (ms since Exotel connected) plus first-occurrence latencies."""

    def __init__(self):
        self.t0 = time.monotonic()
        self.wall_start = time.time()
        self.events: list[tuple[int, str]] = []
        self.firsts: dict[str, int] = {}

    def ms(self) -> int:
        return int((time.monotonic() - self.t0) * 1000)

    def add(self, event: str, detail: str = "") -> None:
        if len(self.events) < 200:
            self.events.append((self.ms(), f"{event} {detail}".strip()))

    def first(self, key: str) -> bool:
        """Record the first time `key` happens; returns True only on the first call."""
        if key in self.firsts:
            return False
        self.firsts[key] = self.ms()
        self.add(key)
        return True

    def timeline(self) -> list[str]:
        return [f"+{ms}ms {e}" for ms, e in self.events]


# --------------------------------------------------------------------------- debug audio


class AudioRecorder:
    """Writes caller.wav (as received from Exotel) and agent.wav (as sent to Exotel) per call."""

    def __init__(self, base_dir: str, call_sid: str, rate: int):
        self.dir = os.path.join(base_dir, time.strftime("%Y%m%d-%H%M%S") + "-" + call_sid)
        os.makedirs(self.dir, exist_ok=True)
        self.files = {}
        for name in ("caller", "agent"):
            w = wave.open(os.path.join(self.dir, f"{name}.wav"), "wb")
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            self.files[name] = w

    def write(self, track: str, pcm: bytes) -> None:
        self.files[track].writeframes(pcm)

    def close(self) -> None:
        for w in self.files.values():
            w.close()


# --------------------------------------------------------------------------- dashboard

DASHBOARD_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AFV Serializer</title>
<style>
:root{--bg:#fff;--fg:#1d1d1f;--mut:#6e6e73;--line:#e5e5ea;--ok:#1a7f37;--bad:#c62828;--warn:#b26a00}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--fg:#f2f2f7;--mut:#98989f;--line:#2c2c2e;--ok:#3fb950;--bad:#ff6b6b;--warn:#e3a008}}
body{background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:16px}
h1{font-size:18px;margin:0 0 4px}h2{font-size:14px;margin:20px 0 8px;color:var(--mut);font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}
.tile{border:1px solid var(--line);border-radius:8px;padding:10px}.tile b{display:block;font-size:22px}
.tile span{color:var(--mut);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:12.5px}td,th{border-bottom:1px solid var(--line);padding:5px 6px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600}.wrap{overflow-x:auto}code{font-size:12px}
.handoff,.ended,.caller_hangup{color:var(--ok)}.error{color:var(--bad)}.active{color:var(--warn)}
details summary{cursor:pointer;color:var(--mut)}pre{white-space:pre-wrap;margin:4px 0}
</style></head><body>
<h1>AFV Serializer</h1><div id="up" style="color:var(--mut)"></div>
<div class="tiles" id="tiles"></div>
<h2>Active calls</h2><div class="wrap"><table id="active"></table></div>
<h2>Recent calls</h2><div class="wrap"><table id="recent"></table></div>
<script>
const fmt=v=>v==null?'–':(v<10?v.toFixed(2)+'s':Math.round(v)+'s');
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function tick(){
 try{
  const d=await (await fetch('calls'+location.search)).json();const m=d.metrics;
  document.getElementById('up').textContent='up '+Math.round(m.uptimeSeconds/60)+' min · refreshes every 3 s';
  const tot=k=>Object.entries(m.counters).filter(([n])=>n.startsWith(k)).reduce((a,[,v])=>a+v,0);
  const res=r=>Object.entries(m.counters).filter(([n])=>n.startsWith('afv_calls_total')&&n.includes('result='+r)).reduce((a,[,v])=>a+v,0);
  const L=m.latency;
  const tiles=[['Active calls',m.afv_active_calls],['Calls finished',tot('afv_calls_total')],['Handoffs',res('handoff')],
   ['Errors',res('error')],['Avg setup',fmt(L.afv_setup_seconds.avg)],['Avg first agent audio',fmt(L.afv_first_agent_audio_seconds.avg)],
   ['Barge-ins',tot('afv_events_total{direction=afv_to_exotel,event=clear')],['Rejected',tot('afv_exotel_rejected_total')]];
  document.getElementById('tiles').innerHTML=tiles.map(([k,v])=>`<div class="tile"><b>${esc(v)}</b><span>${k}</span></div>`).join('');
  document.getElementById('active').innerHTML='<tr><th>CallSid</th><th>voiceSessionId</th><th>age</th><th>from → to</th><th>caller/agent KB</th><th>barge-ins</th></tr>'+
   (d.active.map(c=>`<tr><td><code>${esc(c.callSid)}</code></td><td><code>${esc(c.voiceSessionId)}</code></td><td>${c.ageSec}s</td><td>${esc(c.from)} → ${esc(c.to)}</td><td>${Math.round(c.stats.caller_bytes_to_afv/1024)} / ${Math.round(c.stats.agent_bytes_to_exotel/1024)}</td><td>${c.stats.clears}</td></tr>`).join('')||'<tr><td colspan=6>none</td></tr>');
  document.getElementById('recent').innerHTML='<tr><th>ended</th><th>CallSid</th><th>result</th><th>reason</th><th>dur</th><th>setup</th><th>1st audio</th><th>timeline</th></tr>'+
   (d.recent.map(c=>`<tr><td>${new Date(c.recordedAt*1000).toLocaleTimeString()}</td><td><code>${esc(c.callSid)}</code><br><code>${esc(c.voiceSessionId)}</code></td><td class="${esc(c.result)}">${esc(c.result)}</td><td>${esc(c.status)} ${esc(c.statusReason)}</td><td>${c.durationSec}s</td><td>${c.latencyMs.setup??'–'}ms</td><td>${c.latencyMs.firstAgentAudio??'–'}ms</td><td><details><summary>${c.timeline.length} events</summary><pre>${esc(c.timeline.join('\\n'))}</pre></details></td></tr>`).join('')||'<tr><td colspan=8>none yet</td></tr>');
 }catch(e){document.getElementById('up').textContent='cannot reach serializer: '+e}
}
tick();setInterval(tick,3000);
</script></body></html>
"""
