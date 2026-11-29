#!/usr/bin/env bash
# Increment 3, stage 2: turn a capture (capture_clean.sh) into one RE2-layout case.
#   export_case.sh RAW_DIR CASE_DIR     e.g. CASE_DIR=$OUT/cases/trackb-ob/clean_baseline/1
# Steps (plan section 7, with review change 4: metrics by range queries, no TSDB snapshot):
#   1. metrics.csv        rcaeval-convert metrics, prometheus/queries-metrics.json, step 1
#   2. simple_metrics.csv rcaeval-convert metrics, prometheus/queries-simple.json (via a temp dir:
#                         the converter always writes metrics.csv)
#   3. traces.csv         rcaeval-convert traces on the collector file
#   4. logs.csv           trackb.kubelogs (service from the stream) -> rcaeval-convert logs
#   5. sender             trackb.add_sender (traces: provrca.sender, unique span ids or fail;
#                         logs: the stream identity)
#   6. inject_time.txt + rcaeval-convert derive (logts, tracets_*, cluster_info.json)
#   7. trackb.writer_table and trackb.check_case -> RAW_DIR/writer-table/, RAW_DIR/check_case.json
#   increment 5: istio-proxy streams -> CASE/istio-proxy-access.jsonl (trackb.envoylogs; not
#   logs.csv), the gRPC code tally -> RAW_DIR/grpc_codes.json, and a stress capture's stress.json
. "$(dirname "$0")/lib.sh"
need_cluster
RAW=$1; CASE=$2
[ -f "$RAW/window.json" ] || { echo "no $RAW/window.json" >&2; exit 1; }
CONVERT="$REPO/.venv/bin/rcaeval-convert"
read -r START END INJECT < <(python3 -c "import json; w=json.load(open('$RAW/window.json')); print(w['start'], w['end'], w['nominal_inject_time'])")
rm -rf "$CASE"; mkdir -p "$CASE"
PORT=${PROM_PORT:-19091}
k -n monitoring port-forward svc/prometheus-server "$PORT:80" > "$RAW/port-forward.log" 2>&1 8>&- &
PF=$!; trap 'pkill -P $PF 2>/dev/null; kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 1; done
log "metrics ($START..$END)"
"$CONVERT" metrics --prometheus-url "http://127.0.0.1:$PORT" --queries "$TRACKB/prometheus/queries-metrics.json" \
  --start "$START" --end "$END" --step 1 --out "$CASE"
TMP=$(mktemp -d)
"$CONVERT" metrics --prometheus-url "http://127.0.0.1:$PORT" --queries "$TRACKB/prometheus/queries-simple.json" \
  --start "$START" --end "$END" --step 1 --out "$TMP"
mv "$TMP/metrics.csv" "$CASE/simple_metrics.csv"; rmdir "$TMP"
log "traces"
"$CONVERT" traces "$RAW/otlp-traces.jsonl" --out "$CASE"
log "logs"
"$PY" -m provrca_bench.trackb.kubelogs "$RAW" "$RAW/logs.jsonl" > "$RAW/kubelogs.json"
# stream errors (a follow that ended early) make the case incomplete: check_case fails on them
"$PY" -m provrca_bench.trackb.kubelogs --stream-errors "$RAW" > "$CASE/log_stream_errors.json"
"$CONVERT" logs "$RAW/logs.jsonl" --field timestamp=timestamp --field container=container \
  --field message=message --field level=level --field req_path=req_path --out "$CASE"
log "istio-proxy streams -> a separate artefact (never logs.csv; increment 5, G2 / K20)"
"$PY" -m provrca_bench.trackb.envoylogs "$RAW" "$CASE/istio-proxy-access.jsonl" > "$RAW/envoylogs.json"
log "sender"
"$PY" -m provrca_bench.trackb.add_sender "$CASE" "$RAW/otlp-traces.jsonl" --logs > "$RAW/add_sender.json"
cat "$RAW/add_sender.json"
log "inject_time + derive"
echo -n "$INJECT" > "$CASE/inject_time.txt"
"$CONVERT" derive "$CASE"
log "writer table (B.10 style)"
"$PY" -m provrca_bench.trackb.writer_table --case "$CASE" --prom-url "http://127.0.0.1:$PORT" \
  --start "$START" --end "$END" --out "$RAW/writer-table" > "$RAW/writer-table.log"
log "gRPC codes observed (descriptive; no rule verdicts)"
"$PY" -m provrca_bench.trackb.grpc_codes --otlp "$RAW/otlp-traces.jsonl" --traces "$CASE/traces.csv" \
  --envoy "$CASE/istio-proxy-access.jsonl" --start "$START" --inject "$INJECT" --end "$END" > "$RAW/grpc_codes.json"
[ -f "$RAW/stress.json" ] && cp "$RAW/stress.json" "$CASE/stress.json"
log "check the case loads"
"$PY" -m provrca_bench.trackb.check_case "$CASE" > "$RAW/check_case.json" || true
grep '"result"' "$RAW/check_case.json" | tail -1
echo "$CASE"
