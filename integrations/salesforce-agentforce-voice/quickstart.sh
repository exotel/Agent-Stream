#!/usr/bin/env bash
# One-command setup for the Exotel <-> Salesforce Agentforce Voice bridge.
#
#   ./quickstart.sh            first run: asks 4-5 questions, creates the key and .env, starts everything,
#                              prints the certificate for Salesforce and the URLs to paste into Exotel
#   ./quickstart.sh            later runs: reuses keys/ and .env, starts again, prints the URLs
#   ./quickstart.sh stop       stops the bridge and the tunnel
#
# Non-interactive: set SF_MY_DOMAIN, SF_ORG_ID, EXOTEL_NUMBER, EXOTEL_ACCOUNT_SID (and optionally
# HANDOFF_TRUNK_SID, PUBLIC_URL) in the environment. PUBLIC_URL = your own https host (skips the tunnel).
set -euo pipefail
cd "$(dirname "$0")"
PORT="${LISTEN_PORT:-8080}"
mkdir -p logs keys

if [ "${1:-}" = "stop" ]; then
  [ -f logs/bridge.pid ] && kill "$(cat logs/bridge.pid)" 2>/dev/null || true
  [ -f logs/tunnel.pid ] && kill "$(cat logs/tunnel.pid)" 2>/dev/null || true
  rm -f logs/bridge.pid logs/tunnel.pid
  echo "Stopped."
  exit 0
fi

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ask() {  # ask VAR "Question" [default] [validation-regex]
  local var="$1" q="$2" def="${3:-}" re="${4:-.}" val="${!1:-}"
  while [ -z "$val" ] || ! [[ "$val" =~ $re ]]; do
    [ -n "$val" ] && echo "  That doesn't look right, try again."
    read -r -p "$q${def:+ [$def]}: " val
    val="${val:-$def}"
  done
  printf -v "$var" '%s' "$val"
}

# 1. Python environment
command -v python3 >/dev/null || { echo "Install Python 3.11+ first (https://www.python.org/downloads/)."; exit 1; }
if [ ! -x .venv/bin/python ]; then
  say "Installing dependencies (one time)..."
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -r requirements.txt
fi

# 2. Signing key (stays on this machine; only the certificate goes to Salesforce)
if [ ! -f keys/afv.key ]; then
  say "Creating your signing key..."
  openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 \
    -keyout keys/afv.key -out keys/afv.crt -subj "/CN=exotel-afv" 2>/dev/null
  chmod 600 keys/afv.key
fi

# 3. Configuration
if [ ! -f .env ]; then
  say "A few details (see docs/GUIDE.md if unsure):"
  ask SF_MY_DOMAIN  "Salesforce My Domain (from https://<this>.my.salesforce-setup.com)" "" '^[A-Za-z0-9-]+$'
  ask SF_ORG_ID     "Salesforce Org ID, 15 characters (Setup > Company Information)" "" '^[0-9A-Za-z]{15}$'
  ask EXOTEL_NUMBER "Your Exotel number in E.164, e.g. +918012345678" "" '^\+[0-9]{8,15}$'
  ask EXOTEL_ACCOUNT_SID "Your Exotel account SID (my.exotel.com > API settings)" "" '^[A-Za-z0-9_-]+$'
  HANDOFF_TRUNK_SID="${HANDOFF_TRUNK_SID:-}"
  if [ -z "$HANDOFF_TRUNK_SID" ] && [ -t 0 ]; then
    read -r -p "Exotel SIP trunk SID for human handoff (optional, Enter to skip): " HANDOFF_TRUNK_SID || true
  fi
  ADMIN_TOKEN="$(openssl rand -hex 24)"
  umask 077
  cat > .env <<EOF
AFV_URL=wss://${SF_MY_DOMAIN}.my.salesforce-scrt.com/voice-bot/ws/v1/session
AFV_ORG_ID=${SF_ORG_ID}
AFV_SUB=
AFV_TO_ADDRESS=${EXOTEL_NUMBER}
AFV_CLIENT_ID=exotel
AFV_PRIVATE_KEY_PATH=keys/afv.key
AFV_ENCODING=auto
ALLOWED_EXOTEL_ACCOUNT_SIDS=${EXOTEL_ACCOUNT_SID}
ADMIN_TOKEN=${ADMIN_TOKEN}
HANDOFF_TRUNK_SID=${HANDOFF_TRUNK_SID}
LISTEN_PORT=${PORT}
EOF
  echo "Saved settings to .env (keep it private)."
fi
ACCOUNT_SID="$(grep -E '^ALLOWED_EXOTEL_ACCOUNT_SIDS=' .env | cut -d= -f2 | cut -d, -f1)"
ADMIN_TOKEN="$(grep -E '^ADMIN_TOKEN=' .env | cut -d= -f2)"

# 4. Start the bridge
if [ -f logs/bridge.pid ] && kill -0 "$(cat logs/bridge.pid)" 2>/dev/null; then
  echo "Bridge already running (pid $(cat logs/bridge.pid))."
else
  nohup .venv/bin/python afv_serializer.py >> logs/bridge.out 2>&1 &
  echo $! > logs/bridge.pid
  for _ in $(seq 1 20); do curl -sf "localhost:$PORT/health" >/dev/null && break; sleep 0.5; done
  curl -sf "localhost:$PORT/health" >/dev/null || { echo "Bridge did not start; see logs/bridge.out"; tail -5 logs/bridge.out; exit 1; }
fi

# 5. Public HTTPS address
if [ -n "${PUBLIC_URL:-}" ]; then
  BASE="${PUBLIC_URL%/}"
else
  command -v cloudflared >/dev/null || {
    echo; echo "Need a public HTTPS address. Either install cloudflared (free, no account):"
    echo "  macOS: brew install cloudflared    Linux: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
    echo "or run with PUBLIC_URL=https://your-host ./quickstart.sh"; exit 1; }
  if ! { [ -f logs/tunnel.pid ] && kill -0 "$(cat logs/tunnel.pid)" 2>/dev/null; }; then
    nohup cloudflared tunnel --url "http://localhost:$PORT" > logs/tunnel.log 2>&1 &
    echo $! > logs/tunnel.pid
  fi
  BASE=""
  for _ in $(seq 1 40); do
    BASE="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' logs/tunnel.log | tail -1 || true)"
    [ -n "$BASE" ] && curl -sf -m 5 "$BASE/health" >/dev/null && break
    sleep 1
  done
  [ -n "$BASE" ] || { echo "Tunnel did not come up; see logs/tunnel.log"; exit 1; }
fi
HOST="${BASE#https://}"

say "1) Salesforce: paste this certificate into your channel's Public Key (Agentforce Voice Setup):"
cat keys/afv.crt
say "2) Exotel flow (App Bazaar) - copy these:"
echo "   Voicebot applet URL : wss://$HOST/$ACCOUNT_SID/exotel?sample-rate=24000   (sample rate 24000)"
echo "   Passthru applet URL : https://$HOST/passthru   (200 -> Connect, 302 -> Hangup)"
echo "   Connect applet      : Dynamic URL https://$HOST/connect   (on Passthru's 200 branch)"
say "3) Check and watch:"
echo "   Health    : https://$HOST/health"
echo "   Dashboard : https://$HOST/dashboard?token=$ADMIN_TOKEN"
echo "   Logs      : tail -f logs/afv-serializer.log      Stop: ./quickstart.sh stop"
[ -z "${PUBLIC_URL:-}" ] && echo "   Note: the trycloudflare address changes on every restart; use PUBLIC_URL with your own host for production."
exit 0
