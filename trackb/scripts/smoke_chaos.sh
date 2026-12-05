#!/usr/bin/env bash
# Increment 5 smoke check: one short Chaos Mesh fault on one target, not exported as an incident.
#   smoke_chaos.sh FAULT TARGET     FAULT in cpu|mem|disk|socket|delay|loss; TARGET an `app` label
#   PRE/POST seconds (default 180 + 180). Only the JSON check output is kept:
#   out/smoke-chaos-<ts>-<fault>-<target>/{smoke.json,fault-check.json,chaos.yaml,chaos-status.json[,k18.json]}.
# disk and socket run through the scripted injector (inject_stressng.sh; Chaos Mesh 2.8.8 drops
# stressngStressors): injector/injector.json replaces chaos-status.json and inject = its
# inject_time (first stress-ng worker started). Decision 3 (decisions log 2026-11-29): the check
# fails unless the fault process ran (fault_check: StressChaos startTime/uid, NetworkChaos
# AllInjected, the injector's own start check), never only because the object applied.
. "$(dirname "$0")/lib.sh"
need_cluster
cluster_lock
need_no_stressng
FAULT=$1; TARGET=$2;
case $FAULT in delay|loss) need_netchaos ;; esac
PRE=${PRE:-180}; POST=${POST:-180}
D="$OUT/smoke-chaos-$(date -u +%Y%m%dT%H%M%SZ)-$FAULT-$TARGET"; mkdir -p "$D"
NAME="smoke-$FAULT-$(echo "$TARGET" | tr -cd 'a-z')"
sed -e "s|__NAME__|$NAME|" -e "s|__TARGET__|$TARGET|" -e "s|__DURATION__|${POST}s|" \
  "$TRACKB/chaos/templates/$FAULT.yaml" > "$D/chaos.yaml"
L0=$(collector_lines)
START=$(date +%s)
NOMINAL=$((START + PRE))
log "smoke $FAULT on $TARGET: pre ${PRE}s"
case $FAULT in disk|socket) INJECTOR=1 ;; *) INJECTOR=0 ;; esac
# inject_time = the fault process start for every type (decisions log "Incident validity rules",
# decision 3); the issue time is kept beside it in fault-check.json
if [ "$INJECTOR" = 1 ]; then
  rm -f "$D/chaos.yaml"
  # preflight up to 45 s before the nominal time, exec at it; `cluster_lock nested` reuses this lock
  LEAD=$(( PRE < 45 ? PRE : 45 )); sleep $((PRE - LEAD))
  "$TRACKB/scripts/inject_stressng.sh" "$FAULT" "$TARGET" "$POST" "$D/injector" --start-at "$NOMINAL" || true
  "$PY" -m provrca_bench.trackb.fault_check "$D/injector/injector.json" > "$D/fault-check.json" || true
  END=$(python3 -c "import json; e=json.load(open('$D/injector/injector.json'))['epochs']; print(int(e.get('stop_issued') or e.get('stopped') or 0))" 2>/dev/null || echo 0)
  [ "$END" -gt "$NOMINAL" ] || END=$(date +%s)
  sleep 20
else
  sleep "$PRE"
  ISSUED=$(date +%s.%N)
  k apply -f "$D/chaos.yaml" >/dev/null
  sleep 20
  KIND=$(awk '/^kind:/{print tolower($2); exit}' "$D/chaos.yaml")
  k -n ob get "$KIND" "$NAME" -o json > "$D/chaos-status.json"     # AllInjected / per-pod records
  "$PY" -m provrca_bench.trackb.fault_check "$D/chaos-status.json" --issued "$ISSUED" > "$D/fault-check.json" || true
  sleep $((NOMINAL + POST - $(date +%s)))
  END=$(date +%s)
  k delete -f "$D/chaos.yaml" --wait=true >/dev/null || true
  sleep 20     # the last rate() points need one more scrape
fi
INJECT=$(python3 -c "import json; s=json.load(open('$D/fault-check.json')).get('started'); print(int(s) if s else 0)" 2>/dev/null || echo 0)
[ "$INJECT" -gt 0 ] || INJECT=$NOMINAL      # the fault check fails then, and so does the smoke
PORT=${PROM_PORT:-$((19100 + RANDOM % 800))}
k -n monitoring port-forward svc/prometheus-server "$PORT:80" > /dev/null 2>&1 8>&- &
# `|| true` on pkill: it returns 1 when the pid has no children, and under `set -e` that 1,
# in a trap, ends the shell at the trap's first command (4 Dec: it rejected a complete cpu
# dose probe; 09-results/p5/2026-12-04-cpu-probe-failure/).
PF=$!; trap 'pkill -P $PF 2>/dev/null || true; kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 1; done
K18=()
if [ "$FAULT" = loss ]; then
  TMP=$(mktemp -d)
  collector_copy "$TMP/all.jsonl"
  tail -n +"$((L0 + 1))" "$TMP/all.jsonl" > "$TMP/slice.jsonl"
  "$REPO/.venv/bin/rcaeval-convert" traces "$TMP/slice.jsonl" --out "$TMP/case" >/dev/null
  "$PY" -m provrca_bench.trackb.grpc_codes --otlp "$TMP/slice.jsonl" --traces "$TMP/case/traces.csv" \
    --start "$START" --inject "$INJECT" --end "$END" > "$D/codes.json"
  python3 -c "import json,sys; json.dump(json.load(open('$D/codes.json'))['k18'], open('$D/k18.json','w'), indent=1)"
  rm -rf "$TMP"
  K18=(--k18 "$D/k18.json")
fi
"$PY" -m provrca_bench.trackb.smoke --fault "$FAULT" --target "$TARGET" --prom-url "http://127.0.0.1:$PORT" \
  --start "$START" --inject "$INJECT" --end "$END" "${K18[@]}" --fault-check "$D/fault-check.json" > "$D/smoke.json" || true
python3 -c "import json; r=json.load(open('$D/smoke.json')); print(json.dumps({'dir':'$D','fault':r['fault'],'target':r['target'],'result':r['result'],'fault_process':r.get('fault_check',{}).get('result'),'moved':r['moved'],'k18':r.get('k18',{}).get('result')}))"
