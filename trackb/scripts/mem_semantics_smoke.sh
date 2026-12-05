#!/usr/bin/env bash
# mem_semantics_smoke.sh — settle Chaos Mesh 2.8.8 memStress `size` semantics (total vs per worker)
# before any mem dose probe (decisions log 2026-11-29 "Dose-rule probes", 30 Nov addition; review R6).
#
#   mem_semantics_smoke.sh [TARGET] [SIZE] [DURATION] [SETTLE]
#     TARGET    app label, default checkoutservice
#     SIZE      memStress size, default 32MB   (committed template uses 64MB)
#     DURATION  fault seconds, default 60
#     SETTLE    seconds to wait for baseline between the two runs, default 180
#
# Not an incident, never exported, never part of the 30. Two runs: workers 1 then workers 4.
# Evidence per run: StressChaos status, the memStress argv and RSS of every memStress process on the
# node, the target's containerStatuses through the run, and container_memory_usage_bytes at 1 s.
. "$(dirname "$0")/lib.sh"
need_cluster
cluster_lock
need_no_stressng

TARGET=${1:-checkoutservice}
SIZE=${2:-32MB}
DUR=${3:-60}
SETTLE=${4:-180}
PRE=${PRE:-120}

D="$OUT/mem-semantics-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$D"
echo "{\"target\":\"$TARGET\",\"size\":\"$SIZE\",\"duration\":$DUR,\"pre\":$PRE,\"settle\":$SETTLE}" > "$D/params.json"

PORT=${PROM_PORT:-$((19100 + RANDOM % 800))}
k -n monitoring port-forward svc/prometheus-server "$PORT:80" >/dev/null 2>&1 8>&- &
PF=$!
cleanup() { k -n ob delete stresschaos -l smoke=mem-semantics --timeout=120s >/dev/null 2>&1 || true
            pkill -P $PF 2>/dev/null || true; kill $PF 2>/dev/null || true; }
trap cleanup EXIT
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 1; done

promrange() {   # promrange QUERY START END STEP -> JSON
  curl -sfG "http://127.0.0.1:$PORT/api/v1/query_range" \
    --data-urlencode "query=$1" --data-urlencode "start=$2" --data-urlencode "end=$3" --data-urlencode "step=$4"
}
USAGE="container_memory_usage_bytes{namespace=\"ob\",container=\"server\",pod=~\"$TARGET-.*\"}"
WSS="container_memory_working_set_bytes{namespace=\"ob\",container=\"server\",pod=~\"$TARGET-.*\"}"

node_of() { k -n ob get pod -l "app=$TARGET" -o jsonpath='{.items[0].spec.nodeName}'; }
memstress_procs() {   # argv + RSS of every memStress process on the target's node
  docker exec "$(node_of)" sh -c '
    for d in /proc/[0-9]*; do
      c=$(cat "$d/comm" 2>/dev/null) || continue
      case "$c" in memStress*)
        printf "%s\t" "${d#/proc/}"
        tr "\0" " " < "$d/cmdline" 2>/dev/null
        printf "\t"
        awk "/^VmRSS:/{print \$2\" \"\$3}" "$d/status" 2>/dev/null
        printf "\n" ;;
      esac
    done' 2>/dev/null || true
}

run_one() {   # run_one WORKERS
  local W=$1 RD="$D/w$1"; mkdir -p "$RD"
  log "mem semantics: $TARGET workers=$W size=$SIZE for ${DUR}s"
  sed -e "s|__NAME__|memsem-w$W|" -e "s|__TARGET__|$TARGET|" -e "s|__DURATION__|${DUR}s|" \
      -e "s|workers: 1, size: \"64MB\"|workers: $W, size: \"$SIZE\"|" \
      "$TRACKB/chaos/templates/mem.yaml" > "$RD/chaos.yaml"
  python3 - "$RD/chaos.yaml" <<'PY'
import sys,re
p=sys.argv[1]; s=open(p).read()
assert 'memory:' in s, 'not the memory template'
open(p,'w').write(s.replace('metadata: {name: memsem', 'metadata: {labels: {smoke: mem-semantics}, name: memsem'))
PY
  k -n ob get pod -l "app=$TARGET" -o json > "$RD/pods-before.json"
  local T0; T0=$(date +%s)
  sleep 2
  k apply -f "$RD/chaos.yaml" >/dev/null
  local ISSUED; ISSUED=$(date +%s)
  # poll the object and the processes through the fault
  ( for _ in $(seq $((DUR / 5))); do
      { k -n ob get stresschaos "memsem-w$W" -o json; echo; } >> "$RD/chaos-status.jsonl" 2>/dev/null || true
      { echo "--- $(date +%s)"; memstress_procs; } >> "$RD/memstress-procs.txt"
      k -n ob get pod -l "app=$TARGET" -o json | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({"t":__import__("time").time(),"items":[{"name":i["metadata"]["name"],"statuses":i["status"].get("containerStatuses",[])} for i in d["items"]]}))' >> "$RD/target-status.jsonl" 2>/dev/null || true
      sleep 5
    done ) &
  local POLL=$!
  sleep "$DUR"
  wait $POLL 2>/dev/null || true
  local T1; T1=$(date +%s)
  k delete -f "$RD/chaos.yaml" --wait=true --timeout=120s >/dev/null 2>&1 || true
  sleep 20
  promrange "$USAGE" "$((T0 - PRE))" "$((T1 + 60))" 15 > "$RD/usage.json"
  promrange "$WSS"   "$((T0 - PRE))" "$((T1 + 60))" 15 > "$RD/working_set.json"
  echo "{\"workers\":$W,\"t0\":$T0,\"issued\":$ISSUED,\"t1\":$T1}" > "$RD/window.json"
}

run_one 1
log "settling ${SETTLE}s"
sleep "$SETTLE"
run_one 4
echo "$D"
