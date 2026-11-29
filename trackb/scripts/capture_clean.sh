#!/usr/bin/env bash
# Increment 3, stage 1: one clean capture (no fault, no attacker), load generator on.
#   PRE+POST seconds (default 720+720, as RE2-OB's 12 + 12 min) of traces (collector file, fresh
#   after a collector restart), then, before anything restarts, every app container's log
#   stream via `kubectl logs --timestamps` (one file per pod/container; the service name comes
#   from the pod's owner, i.e. the kubelet's stream, never from the log body), and the pod list.
#   Metrics stay in Prometheus; stage 2 (export_case.sh) pulls them with rcaeval-convert.
# Writes RAW=$OUT/capture-<ts>/ with window.json; prints its path.
. "$(dirname "$0")/lib.sh"
need_cluster
PRE=${PRE:-720}; POST=${POST:-720}
RAW=${RAW:-$OUT/capture-$(date -u +%Y%m%dT%H%M%SZ)}; mkdir -p "$RAW/logs"
log "removing attacker-pod / probes so the capture is clean"
remove_attacker
k -n ob delete deploy strip-check --ignore-not-found --wait=true >/dev/null
k -n ob delete pod -l app=trackb-probe --ignore-not-found --wait=true >/dev/null
[ -z "$(k -n ob get pods -o name | grep -E 'attacker|strip-check|probe' || true)" ] \
  || { echo "non-OB pods still in ob" >&2; exit 1; }
for d in $(k -n ob get deploy -o name); do k -n ob rollout status "$d" --timeout=300s >/dev/null; done
log "restarting the collector for a clean file"
k -n observability rollout restart deploy/otel-collector >/dev/null
k -n observability rollout status deploy/otel-collector --timeout=300s >/dev/null
sleep 5
START=$(date +%s); END=$((START + PRE + POST)); INJECT=$((START + PRE))
python3 -c "import json,sys; print(json.dumps({'start': $START, 'end': $END, 'nominal_inject_time': $INJECT, 'pre_s': $PRE, 'post_s': $POST, 'fault': None, 'note': 'clean baseline: no fault injected; inject_time is the capture midpoint'}))" > "$RAW/window.json"
k -n ob get pods -o json > "$RAW/pods-start.json"
log "capturing $((PRE + POST)) s (until $(date -u -d @$END +%H:%M:%SZ))"
sleep $((END - $(date +%s) + 10))
log "exporting the collector file and the log streams"
collector_copy "$RAW/otlp-traces.jsonl"
SINCE=$(date -u -d @"$START" +%Y-%m-%dT%H:%M:%SZ)
k -n ob get pods -o json > "$RAW/pods.json"
python3 - "$RAW/pods.json" > "$RAW/containers.tsv" <<'PY'
import json, sys
for p in json.load(open(sys.argv[1]))["items"]:
    for c in p["spec"]["containers"]:
        print(p["metadata"]["name"], c["name"], sep="\t")
    for c in p["spec"].get("initContainers", []):
        if c.get("restartPolicy") == "Always":   # native sidecars (istio-proxy)
            print(p["metadata"]["name"], c["name"], sep="\t")
PY
while IFS=$'\t' read -r pod ctr; do
  k -n ob logs "$pod" -c "$ctr" --timestamps --since-time="$SINCE" > "$RAW/logs/${pod}__${ctr}.log"
done < "$RAW/containers.tsv"
k -n ob get pods -o wide > "$RAW/pods.txt"
python3 -c "import json; d=json.load(open('$RAW/pods.json')); print(json.dumps({p['metadata']['name']: sum(c.get('restartCount',0) for c in p['status'].get('containerStatuses',[])) for p in d['items']}))" > "$RAW/restarts.json"
( cd "$RAW" && sha256sum otlp-traces.jsonl logs/*.log > SHA256SUMS )
echo "$RAW"
