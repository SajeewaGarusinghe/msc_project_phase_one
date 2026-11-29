#!/usr/bin/env bash
# Increment 5 smoke check: one short Chaos Mesh fault on one target, not exported as an incident.
#   smoke_chaos.sh FAULT TARGET     FAULT in cpu|mem|disk|socket|delay|loss; TARGET an `app` label
#   PRE/POST seconds (default 180 + 180). Only the JSON check output is kept:
#   out/smoke-chaos-<ts>-<fault>-<target>/{smoke.json,chaos.yaml,chaos-status.json[,k18.json]}.
. "$(dirname "$0")/lib.sh"
need_cluster
cluster_lock
FAULT=$1; TARGET=$2;
case $FAULT in delay|loss) need_netchaos ;; esac
 PRE=${PRE:-180}; POST=${POST:-180}
D="$OUT/smoke-chaos-$(date -u +%Y%m%dT%H%M%SZ)-$FAULT-$TARGET"; mkdir -p "$D"
NAME="smoke-$FAULT-$(echo "$TARGET" | tr -cd 'a-z')"
sed -e "s|__NAME__|$NAME|" -e "s|__TARGET__|$TARGET|" -e "s|__DURATION__|${POST}s|" \
  "$TRACKB/chaos/templates/$FAULT.yaml" > "$D/chaos.yaml"
L0=$(collector_lines)
START=$(date +%s)
log "smoke $FAULT on $TARGET: pre ${PRE}s"
sleep "$PRE"
INJECT=$(date +%s)
k apply -f "$D/chaos.yaml" >/dev/null
sleep 20
KIND=$(awk '/^kind:/{print tolower($2); exit}' "$D/chaos.yaml")
k -n ob get "$KIND" "$NAME" -o json > "$D/chaos-status.json"     # AllInjected / per-pod records
sleep $((INJECT + POST - $(date +%s)))
END=$(date +%s)
k delete -f "$D/chaos.yaml" --wait=true >/dev/null || true
sleep 20     # the last rate() points need one more scrape
PORT=${PROM_PORT:-$((19100 + RANDOM % 800))}
k -n monitoring port-forward svc/prometheus-server "$PORT:80" > /dev/null 2>&1 8>&- &
PF=$!; trap 'pkill -P $PF 2>/dev/null; kill $PF 2>/dev/null || true' EXIT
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
  --start "$START" --inject "$INJECT" --end "$END" "${K18[@]}" > "$D/smoke.json" || true
python3 -c "import json; r=json.load(open('$D/smoke.json')); print(json.dumps({'dir':'$D','fault':r['fault'],'target':r['target'],'result':r['result'],'moved':r['moved'],'k18':r.get('k18',{}).get('result')}))"
