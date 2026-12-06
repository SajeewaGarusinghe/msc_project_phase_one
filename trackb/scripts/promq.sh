#!/usr/bin/env bash
# promq.sh 'PROMQL' [TIME]: one instant query against Prometheus through a short port-forward;
# prints "labels value" per series. Used for the increment 5 parity measurements and checks.
. "$(dirname "$0")/lib.sh"
PORT=${PROM_PORT:-$((19100 + RANDOM % 800))}   # a fresh port per call: back-to-back calls collide otherwise
k -n monitoring port-forward svc/prometheus-server "$PORT:80" >/dev/null 2>&1 8>&- &
# `|| true` on pkill: it returns 1 when the pid has no children, and under `set -e` that 1,
# in a trap, ends the shell at the trap's first command (4 Dec: it rejected a complete cpu
# dose probe; 09-results/p5/2026-12-04-cpu-probe-failure/).
PF=$!; trap 'pkill -P $PF 2>/dev/null || true; kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 0.5; done
curl -sfG "http://127.0.0.1:$PORT/api/v1/query" --data-urlencode "query=$1" ${2:+--data-urlencode "time=$2"} \
  | python3 -c '
import json,sys
for r in json.load(sys.stdin)["data"]["result"]:
    print(json.dumps(r["metric"],sort_keys=True), r["value"][1])'
