#!/usr/bin/env bash
# Stop Shared Market Feeder only. Never touches LIVE / DRYRUN / SHADOW.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIDF="$DIR/data/market_feeder/market_feeder.pid"

if [[ ! -f "$PIDF" ]]; then
  echo "no pid file"
  exit 0
fi
PID="$(cat "$PIDF" || true)"
if [[ -z "${PID:-}" ]]; then
  rm -f "$PIDF"
  echo "empty pid file removed"
  exit 0
fi
if ! ps -p "$PID" >/dev/null 2>&1; then
  rm -f "$PIDF"
  echo "not running (stale pid=$PID)"
  exit 0
fi
kill -TERM "$PID"
for _ in $(seq 1 20); do
  if ! ps -p "$PID" >/dev/null 2>&1; then
    rm -f "$PIDF"
    echo "market_feeder stopped pid=$PID"
    echo "LIVE/DRYRUN/SHADOW untouched"
    exit 0
  fi
  sleep 0.5
done
echo "still alive after TERM; sending KILL" >&2
kill -KILL "$PID" || true
rm -f "$PIDF"
echo "market_feeder killed pid=$PID"
