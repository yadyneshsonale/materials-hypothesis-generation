#!/usr/bin/env bash
# Supervisor for the public hypothesis agent. Starts and keeps alive (checked every 20 s):
#   1. the FastAPI app (uvicorn on 127.0.0.1:8810, the repository's .venv),
#   2. the ngrok tunnel to port 8810 (free account: its fixed dev domain; the URL is written to public_url.txt),
# and stops both at the deadline: 72 h after the first launch (stored in .stop_at, so restarts keep it).
# Needs app.env (see app.env.example; never committed).
# Usage: ./run.sh          (run detached; logs in logs/)
#        ./run.sh stop     (stop everything now)
set -uo pipefail
cd "$(dirname "$0")"
D=$PWD
ROOT=$(dirname "$D")
LOG=$D/logs/supervisor.log
PIDS=$D/.pids
mkdir -p logs "$PIDS"

stop_all() {
  for f in "$PIDS"/*.pid; do
    [ -f "$f" ] || continue
    [ "$(basename "$f")" = supervisor.pid ] && continue
    p=$(cat "$f"); kill "$p" 2>/dev/null; sleep 1; kill -9 "$p" 2>/dev/null
    rm -f "$f"
  done
}
if [ "${1:-}" = stop ]; then
  [ -f "$PIDS/supervisor.pid" ] && kill "$(cat "$PIDS/supervisor.pid")" 2>/dev/null
  stop_all; rm -f "$PIDS/supervisor.pid"; echo "$(date -u +%FT%TZ) stopped by hand" >> "$LOG"; exit 0
fi
[ -f app.env ] || { echo "app.env is missing: copy app.env.example and fill it in" >&2; exit 1; }
echo $$ > "$PIDS/supervisor.pid"

[ -f .stop_at ] || echo $(( $(date +%s) + ${MHG_HOURS:-72} * 3600 )) > .stop_at
STOP_AT=$(cat .stop_at)
set -a; . ./app.env; set +a
export MHG_STOP_AT=$STOP_AT MHG_HTTPS_ONLY=1 MATHG_TRAPI_LOG=$D/logs/trapi.jsonl PYTHONUNBUFFERED=1
trap 'stop_all; rm -f "$PIDS/supervisor.pid"; echo "$(date -u +%FT%TZ) supervisor exit" >> "$LOG"; exit 0' TERM INT

alive() { [ -f "$PIDS/$1.pid" ] && kill -0 "$(cat "$PIDS/$1.pid")" 2>/dev/null; }
start() {  # name, command...
  local name=$1; shift
  (cd "$ROOT" && exec setsid "$@" >> "$D/logs/$name.log" 2>&1 < /dev/null) &
  echo $! > "$PIDS/$name.pid"
  echo "$(date -u +%FT%TZ) started $name (pid $!)" >> "$LOG"
}

echo "$(date -u +%FT%TZ) supervisor up; stops at $(date -u -d @"$STOP_AT" +%FT%TZ)" >> "$LOG"
while [ "$(date +%s)" -lt "$STOP_AT" ]; do
  alive app || start app "$ROOT/.venv/bin/uvicorn" app:app --app-dir "$D" --host 127.0.0.1 --port 8810 \
    --workers 1 --proxy-headers --forwarded-allow-ips 127.0.0.1 --timeout-keep-alive 30
  alive ngrok || start ngrok ngrok http 8810 --log stdout --log-format logfmt
  url=$(curl -s -m 5 http://127.0.0.1:4040/api/tunnels | python3 -c \
    "import json,sys; t=json.load(sys.stdin)['tunnels']; print(next((x['public_url'] for x in t if x['public_url'].startswith('https')), ''))" 2>/dev/null)
  if [ -n "$url" ] && [ "$url" != "$(cat public_url.txt 2>/dev/null)" ]; then
    echo "$url" > public_url.txt; echo "$(date -u +%FT%TZ) public url $url" >> "$LOG"
  fi
  sleep 20
done
echo "$(date -u +%FT%TZ) deadline reached; stopping" >> "$LOG"
stop_all
rm -f "$PIDS/supervisor.pid"
