#!/bin/sh
# End-to-end local test: unit tests, then mock AFV + one serializer (AFV_ENCODING=auto) + simulated
# Exotel calls at 24 kHz and 8 kHz, admin auth, readiness, and a graceful-shutdown drain.
# No Salesforce, no phone. Uses its own ports, so a live serializer on 8080 is untouched.
cd "$(dirname "$0")"
PY=${PYTHON:-.venv/bin/python}
./make_dev_keys.sh >/dev/null
mkdir -p logs/test
TP=${TEST_PORT:-18080}; MP=${TEST_MOCK_PORT:-19090}
RATES=${RATE:-"24000 16000 8000"}
TOKEN=testtoken
FAILED=0
fail() { echo "FAIL: $*"; FAILED=1; }

echo "=== unit tests ==="
"$PY" -m unittest -q test_units 2>&1 | tail -3 || FAILED=1

WP=$((TP + 7))
"$PY" - "$WP" > logs/test/webhook.jsonl 2>/dev/null <<'PYEOF' &
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        print(body.decode(), flush=True)
        self.send_response(204); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PYEOF
HOOK=$!
mkdir -p logs/test
MOCK_PORT=$MP MOCK_PUBLIC_CERT=keys/dev-public.crt "$PY" mock_afv.py > logs/mock_afv.log 2>&1 &
MOCK=$!
AFV_SERIALIZER_ENV=/dev/null LISTEN_PORT=$TP AFV_URL=ws://localhost:$MP/voice-bot/ws/v1/session \
  AFV_ORG_ID=00DSF000001lfqD AFV_CLIENT_ID=exotel-local AFV_PRIVATE_KEY_PATH=keys/dev-private.pem \
  SIP_TRUNK_SID=trtest123 HANDOFF_TRUNK_SID=trhuman1 OUTCOME_WEBHOOK_URL=http://127.0.0.1:$WP/hook AFV_ENCODING=auto DRAIN_AGENT_AUDIO_SECONDS=3 EXOTEL_IDLE_TIMEOUT_SECONDS=3 ADMIN_TOKEN=$TOKEN \
  SHUTDOWN_GRACE_SECONDS=20 LOG_DIR=logs/test RECORD_AUDIO_DIR=${RECORD_AUDIO_DIR:-} \
  "$PY" afv_serializer.py > logs/serializer.log 2>&1 &
SER=$!
trap 'kill $MOCK $SER $HOOK 2>/dev/null' EXIT
sleep 1.5

for rate in $RATES; do
  for s in hangup handoff end bargein garbage idle earlydtmf; do
    echo "=== scenario: $s ($rate Hz) ==="
    "$PY" exotel_sim.py --url "ws://localhost:$TP/exotel" --rate "$rate" --scenario "$s" --token $TOKEN > logs/test/sim_last.txt 2>&1
    grep -E "^(PASS|FAIL)" logs/test/sim_last.txt || FAILED=1
    [ "$s" = handoff ] && cp logs/test/sim_last.txt logs/test/handoff_last.txt
  done
done

echo "=== account SID in URL ==="
"$PY" exotel_sim.py --url "ws://localhost:$TP/simaccount/exotel" --rate 24000 --scenario end --token $TOKEN | grep -q "^PASS" || fail "/simaccount/exotel call failed"
"$PY" exotel_sim.py --url "ws://localhost:$TP/otheraccount/exotel" --rate 24000 --scenario end --token $TOKEN | grep -q "EXOTEL_ACCOUNT_MISMATCH" || fail "account mismatch not rejected"
[ "$(curl -s -o /dev/null -w '%{http_code}' localhost:$TP/a/b/exotel)" = 404 ] || fail "nested path not 404"

echo "=== SIP Connect Dynamic URL ==="
curl -s "localhost:$TP/sip-connect?CallSid=qa1&CallFrom=09876543210&CallTo=08012345678" > logs/test/sip.json
"$PY" - logs/test/sip.json <<'PYEOF' || fail "/sip-connect reply invalid"
import json, sys
d = json.load(open(sys.argv[1]))
assert d["destination"] == {"trunk": "trtest123"}, d
name, val = d["custom_params"].split("=", 1)
assert name == "User-to-User" and val.endswith(";encoding=hex"), d["custom_params"][:60]
body = json.loads(bytes.fromhex(val.split(";")[0]))
assert set(body) == {"orgId", "scrt2Domain", "token"}, body.keys()
PYEOF
grep -q "handshake without x-client-trace-id" logs/mock_afv.log && fail "x-client-trace-id not sent"

echo "=== human handoff: Connect Dynamic URL with Agentforce context ==="
HSID=$(grep -h -oE "simcall[0-9a-f]+" logs/test/handoff_last.txt 2>/dev/null | head -1)
curl -s "localhost:$TP/connect?CallSid=$HSID" > logs/test/connect.json
"$PY" - logs/test/connect.json "$HSID" <<'PYEOF' || fail "/connect reply invalid"
import json, sys
d = json.load(open(sys.argv[1]))
assert d["destination"] == {"trunk": "trhuman1"}, d
p = dict(x.split("=", 1) for x in d["custom_params"].split("&"))
assert p["X-AFV-CallSid"] == sys.argv[2] and p["X-AFV-Status"] == "HANDOFF" and p.get("X-AFV-Session"), p
PYEOF
[ "$(curl -s "localhost:$TP/connect?CallSid=$HSID&trunk=sip:trother9" | grep -o '"trunk": "trother9"')" ] || fail "/connect ?trunk= override"
curl -s "localhost:$TP/connect?CallSid=$HSID&trunk=bad%20id%22" | grep -q '"trunk": "trhuman1"' || fail "/connect bad ?trunk= not ignored"
grep -q '"result": "handoff"' logs/test/webhook.jsonl || fail "outcome webhook not delivered"

echo "=== bot failure: bot never reached the bridge -> human (BOT_FAILURE_ACTION=human) ==="
[ "$(curl -s -o /dev/null -w '%{http_code}' "localhost:$TP/passthru?CallSid=nobotcall1")" = 200 ] || fail "bot failure passthru not 200"
curl -s "localhost:$TP/connect?CallSid=nobotcall1" | grep -q 'X-AFV-Status=BOT_FAILED&X-AFV-Reason=NO_BOT_SESSION' || fail "bot failure /connect headers"

echo "=== admin auth, readiness ==="
[ "$(curl -s -o /dev/null -w '%{http_code}' localhost:$TP/calls)" = 401 ] || fail "/calls without token not 401"
[ "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" localhost:$TP/calls)" = 200 ] || fail "/calls with token not 200"
[ "$(curl -s -o /dev/null -w '%{http_code}' "localhost:$TP/dashboard?token=$TOKEN")" = 200 ] || fail "dashboard with token not 200"
[ "$(curl -s -o /dev/null -w '%{http_code}' localhost:$TP/ready)" = 200 ] || fail "/ready not 200"
curl -s -H "Authorization: Bearer $TOKEN" localhost:$TP/metrics > logs/test/metrics.txt
curl -s -H "Authorization: Bearer $TOKEN" localhost:$TP/calls > logs/test/calls.json
grep -q 'afv_event_loop_lag_seconds' logs/test/metrics.txt || fail "loop lag metric missing"
grep -q 'afv_bad_frames_total{side="exotel"}' logs/test/metrics.txt || fail "bad frame metric missing"

echo "=== graceful shutdown: SIGTERM during a live call ==="
"$PY" exotel_sim.py --url "ws://localhost:$TP/exotel" --rate 24000 --scenario hangup --token $TOKEN > logs/test/drain.txt 2>&1 &
SIM=$!
sleep 1
kill -TERM $SER
sleep 0.5
[ "$(curl -s -o /dev/null -w '%{http_code}' localhost:$TP/ready)" = 503 ] || fail "/ready not 503 while draining"
wait $SIM; grep -q "^PASS" logs/test/drain.txt || fail "call did not survive shutdown drain: $(grep FAIL logs/test/drain.txt)"
for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 $SER 2>/dev/null || break; sleep 0.5; done
kill -0 $SER 2>/dev/null && fail "serializer still running after drain"

echo; [ $FAILED = 0 ] && echo "ALL TESTS PASSED" || echo "SOME TESTS FAILED (see logs/)"
exit $FAILED
