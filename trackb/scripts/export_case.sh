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
# Decisions log "Incident validity rules" (29 Nov), before any case file is written: refuses a
# failing fault-process check, fault artefacts or a declared fault without a passing one, and an
# invalid injector run (exit 1); a declared fault: inject_time = the fault process start (refused if
# > 5 s after nominal) and the validity rule on the exported metrics.csv, `up` and collector lag
# (decision 2 as amended; invalid: the case is removed, exit 3, re-run once with
# RERUN_OF set); inc7 review: injector validity (R2), a late start (R5), OOM events and chaos
# liveness (R7) also exit 3, and CASE/.export_complete is written last (R3); every capture: the device check (CASE/device_check.json). cluster_info.json gets
# lsblk and a k3d node's /proc/partitions. A declared fault also needs target-status.jsonl with no
# restart or OOMKill of the target container in the fault window (exit 3; dose-rule entry, amended).
. "$(dirname "$0")/lib.sh"
need_cluster
RAW=$1; CASE=$2
[ -f "$RAW/window.json" ] || { echo "no $RAW/window.json" >&2; exit 1; }
CONVERT="$REPO/.venv/bin/rcaeval-convert"
read -r START END INJECT < <(python3 -c "import json; w=json.load(open('$RAW/window.json')); print(w['start'], w['end'], w['nominal_inject_time'])")
. "$(dirname "$0")/lib_capture.sh"    # has_fault_artefacts, faults_all_ran (functions only)
# ---- refusals and checks before any case file is written (decisions log "Incident validity
# rules", 29 Nov; build review 6) -------------------------------------------------------------
# any failing fault-process check, or fault artefacts / a declared fault without a passing one
for f in "$RAW"/fault-check-*.json; do
  [ -e "$f" ] || continue
  grep -q '"result": "pass"' "$f" || { echo "refusing: failing fault-process check $f" >&2; exit 1; }
done
if has_fault_artefacts "$RAW"; then faults_all_ran "$RAW" || { echo "refusing: no passing fault-process check" >&2; exit 1; }; fi
INJ_LOGS=("$RAW"/injector-*/injector.json)
if [ -e "${INJ_LOGS[0]}" ]; then
  [ "${#INJ_LOGS[@]}" = 1 ] || { echo "more than one injector log in $RAW" >&2; exit 1; }
  cp "${INJ_LOGS[0]}" "$RAW/injector.json"
  # inc7 review R2: started and cleaned up but invalid (container change, `up`, lag, device) -> 3
  # (invalid, re-run once); not started or cleanup not verified -> 1 (stop)
  irc=0; "$PY" -m provrca_bench.trackb.fault_check --injector-exit "$RAW/injector.json" > "$RAW/injector-exit.json" || irc=$?
  case $irc in
    0) ;;
    3) echo "refusing: incident invalid (injector validity: $(python3 -c "import json; print(json.load(open('$RAW/injector-exit.json'))['validity_reasons'])"); re-run once, RERUN_OF=$RAW)" >&2; exit 3 ;;
    *) echo "refusing: injector run not started or cleanup not verified: $(python3 -c "import json; print(json.load(open('$RAW/injector-exit.json'))['problems'])" 2>/dev/null)" >&2; exit 1 ;;
  esac
fi
PORT=${PROM_PORT:-19091}
k -n monitoring port-forward svc/prometheus-server "$PORT:80" > "$RAW/port-forward.log" 2>&1 8>&- &
# `|| true` on pkill: it returns 1 when the pid has no children, and under `set -e` that 1,
# in a trap, ends the shell at the trap's first command (4 Dec: it rejected a complete cpu
# dose probe; 09-results/p5/2026-12-04-cpu-probe-failure/).
PF=$!; trap 'pkill -P $PF 2>/dev/null || true; kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 1; done
PROM="http://127.0.0.1:$PORT"
FAULT_JSON=$(python3 -c "import json; print(json.dumps(json.load(open('$RAW/window.json')).get('fault')))")
TPOD=""; TNODE=""; FWIN=()
if [ "$FAULT_JSON" != null ]; then
  # decision 3: inject_time = the fault process start (fault-check "started"); invalid if > 5 s late
  FC=("$RAW"/fault-check-*.json)
  [ "${#FC[@]}" = 1 ] || { echo "refusing: a declared fault needs exactly one fault-process check (${#FC[@]})" >&2; exit 1; }
  # inc7 review R5: a start time that exists but is late -> 3 (invalid, re-run once); none -> 1
  irc=0; "$PY" -m provrca_bench.trackb.incident_checks inject --nominal "$INJECT" --fault-check "${FC[0]}" > "$RAW/inject-check.json" || irc=$?
  [ "$irc" = 0 ] || { echo "refusing (exit $irc): $(cat "$RAW/inject-check.json")" >&2; [ "$irc" = 3 ] && exit 3; exit 1; }
  INJECT=$(python3 -c "import json; print(json.load(open('$RAW/inject-check.json'))['inject_time_int'])")
  read -r TPOD TNODE FTYPE FDUR < <(python3 - "$RAW" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1]); w = json.loads((raw / "window.json").read_text()); f = w["fault"]
ic = json.loads((raw / "inject-check.json").read_text())
pods = [p for p in json.loads((raw / "pods-start.json").read_text())["items"]
        if p["metadata"].get("labels", {}).get("app") == f["target"]]
if len(pods) != 1:
    sys.exit(f"refusing: {len(pods)} pods of {f['target']} at START")
p = pods[0]
print(p["metadata"]["name"], p["spec"]["nodeName"], f["type"], f.get("duration_s") or w["post_s"])
PY
) || exit 1
  FEND=$(python3 -c "import json; print(json.load(open('$RAW/inject-check.json'))['inject_time'] + $FDUR)")
  FWIN=(--target-pod "$TPOD" --fault-window "$(python3 -c "import json; print(json.load(open('$RAW/inject-check.json'))['inject_time'])")" "$FEND")
  [ "$FTYPE" = disk ] || FWIN=()
  ISTART=$(python3 -c "import json; print(json.load(open('$RAW/inject-check.json'))['inject_time'])")
  # dose-rule entry, amended 29 Nov: a restart or OOMKill of the target container during the fault
  # makes the capture invalid for every fault type (target-status.jsonl from capture_incident.sh;
  # none = not polled = invalid). Invalid: exit 3 before any case file, re-run once with RERUN_OF.
  "$PY" -m provrca_bench.trackb.incident_checks target --status "$RAW/target-status.jsonl" \
    --fault "$ISTART" "$FEND" > "$RAW/target-restart.json" \
    || { echo "refusing: incident invalid (target container restart/OOMKill during the fault; re-run once with the same parameters, RERUN_OF=$RAW): $(python3 -c "import json; print(json.load(open('$RAW/target-restart.json'))['reasons'])")" >&2; exit 3; }
  # inc7 review R7: no OOM event of the target container in the fault window (a Chaos Mesh memStress
  # killed by the OOM killer leaves the container running); absent series = invalid
  "$PY" -m provrca_bench.trackb.incident_checks oom --prom-url "$PROM" --pod "$TPOD" --fault "$ISTART" "$FEND" \
    > "$RAW/oom-check.json" \
    || { echo "refusing: incident invalid (OOM events check: $(python3 -c "import json; print(json.load(open('$RAW/oom-check.json'))['reasons'])" 2>/dev/null); re-run once, RERUN_OF=$RAW)" >&2; exit 3; }
  # inc7 review R7 / A10: a Chaos Mesh fault polled through the fault window (capture_incident.sh)
  case $FTYPE in cpu|mem|delay|loss)
    "$PY" -m provrca_bench.trackb.incident_checks chaos-liveness --polls "$RAW/chaos-liveness.jsonl" \
      --fault "$ISTART" "$FEND" > "$RAW/chaos-liveness.json" \
      || { echo "refusing: incident invalid (chaos liveness: $(python3 -c "import json; print(json.load(open('$RAW/chaos-liveness.json'))['reasons'])"); re-run once, RERUN_OF=$RAW)" >&2; exit 3; } ;;
  esac
fi
# decision 4: the device check over the capture window
ANYNODE=${TNODE:-$(k get nodes -o jsonpath='{.items[0].metadata.name}')}
"$PY" -m provrca_bench.trackb.incident_checks devices --prom-url "$PROM" --start "$START" --end "$END" \
  --node "$ANYNODE" "${FWIN[@]}" > "$RAW/device_check.json" \
  || { echo "refusing: device check failed: $(python3 -c "import json; print(json.load(open('$RAW/device_check.json'))['reasons'])")" >&2; exit 1; }
rm -rf "$CASE"; mkdir -p "$CASE"
cp "$RAW/device_check.json" "$CASE/device_check.json"
for x in target-restart oom-check chaos-liveness; do [ -f "$RAW/$x.json" ] && cp "$RAW/$x.json" "$CASE/${x//-/_}.json"; done
[ -f "$RAW/inject-check.json" ] && cp "$RAW/inject-check.json" "$CASE/inject_times.json"
log "metrics ($START..$END)"
"$CONVERT" metrics --prometheus-url "http://127.0.0.1:$PORT" --queries "$TRACKB/prometheus/queries-metrics.json" \
  --start "$START" --end "$END" --step 1 --out "$CASE"
TMP=$(mktemp -d)
"$CONVERT" metrics --prometheus-url "http://127.0.0.1:$PORT" --queries "$TRACKB/prometheus/queries-simple.json" \
  --start "$START" --end "$END" --step 1 --out "$TMP"
mv "$TMP/metrics.csv" "$CASE/simple_metrics.csv"; rmdir "$TMP"
if [ "$FAULT_JSON" != null ]; then
  # decision 2 (as amended 29 Nov), measured on the exported metrics.csv: every ob service's CPU and
  # memory column <= 1 % NaN and no NaN run > 30 s in the pre and fault windows; `up` of the node's
  # cAdvisor and node-exporter jobs; collector lag. Invalid: the case is removed, exit 3.
  "$PY" -m provrca_bench.trackb.incident_checks validity --prom-url "$PROM" --node "$TNODE" --pod "$TPOD" \
    --pre "$START" "$ISTART" --fault "$ISTART" "$FEND" --lags "$RAW/collector-lag.jsonl" \
    --metrics-csv "$CASE/metrics.csv" > "$RAW/validity.json" \
    || { rm -rf "$CASE"; echo "refusing: incident invalid (decision 2; re-run once with the same parameters, RERUN_OF=$RAW): $(python3 -c "import json; print(json.load(open('$RAW/validity.json'))['reasons'])")" >&2; exit 3; }
  cp "$RAW/validity.json" "$CASE/validity.json"
fi
log "traces"
"$CONVERT" traces "$RAW/otlp-traces.jsonl" --out "$CASE"
# K40 (decided 13 Dec 2026): bound the case to its own window, on both boundaries. The capture runs
# to END+10 and re-reads every log stream post hoc with no end bound, and the trace converter is
# given no window at all, so an untrimmed case carried 4.23 % of its log rows and 3.89 % of its
# spans from outside the window while RE2-OB's released cases carry none. A record is kept iff its
# START is in the closed [START, END]: logs on `timestamp` (ns), spans on `startTime` (us), exactly,
# not on the whole second. Counted into CASE/window_trim.json below; derive runs after the trim, so
# logts/tracets are built from bounded inputs (their VALUES move too -- the latency baseline is
# re-fitted; 09-results/p5/2026-12-13-k40-decision/).
log "window trim: traces -> [$START, $END]"
"$PY" - "$CASE/traces.csv" "$START" "$END" > "$RAW/window-trim-traces.json" <<'PYEOF'
import json, sys
from provrca_bench.trackb.window import Window, trim_traces_csv
print(json.dumps(trim_traces_csv(sys.argv[1], Window(int(sys.argv[2]), int(sys.argv[3])))))
PYEOF
cat "$RAW/window-trim-traces.json"
log "logs"
"$PY" -m provrca_bench.trackb.kubelogs "$RAW" "$RAW/logs.jsonl" "$START" "$END" > "$RAW/kubelogs.json"
# stream errors (a follow that ended early) make the case incomplete: check_case fails on them
"$PY" -m provrca_bench.trackb.kubelogs --stream-errors "$RAW" > "$CASE/log_stream_errors.json"
"$CONVERT" logs "$RAW/logs.jsonl" --field timestamp=timestamp --field container=container \
  --field message=message --field level=level --field req_path=req_path --out "$CASE"
log "istio-proxy streams -> a separate artefact (never logs.csv; increment 5, G2 / K20)"
"$PY" -m provrca_bench.trackb.envoylogs "$RAW" "$CASE/istio-proxy-access.jsonl" "$START" "$END" > "$RAW/envoylogs.json"
log "sender"
"$PY" -m provrca_bench.trackb.add_sender "$CASE" "$RAW/otlp-traces.jsonl" --logs > "$RAW/add_sender.json"
cat "$RAW/add_sender.json"
log "inject_time + derive"
echo -n "$INJECT" > "$CASE/inject_time.txt"
"$CONVERT" derive "$CASE"
# decision 4: lsblk (host = the k3d nodes' kernel) and a k3d node's /proc/partitions in cluster info
python3 - "$CASE/cluster_info.json" "$(lsblk -o NAME,MAJ:MIN,TYPE,SIZE,MOUNTPOINTS 2>&1)" "$(docker exec "$ANYNODE" cat /proc/partitions 2>&1)" "$ANYNODE" <<'PY'
import json, sys
p, lsblk, parts, node = sys.argv[1:5]
d = json.load(open(p))
d["trackb_block_devices"] = {"lsblk_host": lsblk.splitlines(), "proc_partitions_node": parts.splitlines(), "node": node}
json.dump(d, open(p, "w"), indent=1)
PY
# K40: what the trim removed, in the case, so a trim that removed nothing is distinguishable from a
# capture that never overran. Its presence is also what tells G1-T4 to filter its live side (R3-style
# marker, written before check_case so the check can read it).
log "window_trim.json"
"$PY" - "$CASE" "$RAW" "$START" "$END" > /dev/null <<'PYEOF'
import json, pathlib, sys
case, raw = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
start, end = int(sys.argv[3]), int(sys.argv[4])
rows = lambda p: max(sum(1 for _ in open(p)) - 1, 0)
out = {"k40": "window trim at export, decided 2026-12-13; 09-results/p5/2026-12-13-k40-decision/",
       "window": {"start": start, "end": end, "seconds": end - start},
       "predicate": "a record is kept iff its START is in the closed window; exact, not whole-second",
       "traces.csv": json.loads((raw / "window-trim-traces.json").read_text()),
       "logs.csv": json.loads((raw / "kubelogs.json").read_text()).get("window_trim"),
       "istio-proxy-access.jsonl": json.loads((raw / "envoylogs.json").read_text()).get("window_trim"),
       "derived_rows": {f: rows(case / f) for f in ("logts.csv", "tracets_lat.csv", "tracets_err.csv")
                        if (case / f).exists()}}
for k in ("traces.csv", "logs.csv", "istio-proxy-access.jsonl"):
    c = out[k]
    if c and c["kept"] + c["dropped_before_start"] + c["dropped_after_end"] != c["input"]:
        sys.exit(f"window_trim accounting does not close for {k}")
(case / "window_trim.json").write_text(json.dumps(out, indent=1))
PYEOF
log "writer table (B.10 style)"
"$PY" -m provrca_bench.trackb.writer_table --case "$CASE" --prom-url "http://127.0.0.1:$PORT" \
  --start "$START" --end "$END" --out "$RAW/writer-table" > "$RAW/writer-table.log"
log "gRPC codes observed (descriptive; no rule verdicts)"
"$PY" -m provrca_bench.trackb.grpc_codes --otlp "$RAW/otlp-traces.jsonl" --traces "$CASE/traces.csv" \
  --envoy "$CASE/istio-proxy-access.jsonl" --start "$START" --inject "$INJECT" --end "$END" > "$RAW/grpc_codes.json"
[ -f "$RAW/stress.json" ] && cp "$RAW/stress.json" "$CASE/stress.json"
[ -f "$RAW/injector.json" ] && cp "$RAW/injector.json" "$CASE/injector.json"
# the manifest that was actually applied, not just the source template's hash: without it the dose
# recorded in stress.json is only a copy of the shell variable that produced it, and the probe's
# claim about its own dose is unfalsifiable (size-ladder review, change 6)
[ -f "$RAW/chaos.yaml" ] && cp "$RAW/chaos.yaml" "$CASE/chaos-applied.yaml"
log "check the case loads"
"$PY" -m provrca_bench.trackb.check_case "$CASE" > "$RAW/check_case.json" || true
grep '"result"' "$RAW/check_case.json" | tail -1
# inc7 review R3: written last; a probe or incident counts only with this marker (and a ledger rc 0)
python3 - "$CASE" "$RAW" <<'PY'
import hashlib, json, sys, time, pathlib
case, raw = pathlib.Path(sys.argv[1]), sys.argv[2]
json.dump({"raw": raw, "metrics_csv_sha256": hashlib.sha256((case / "metrics.csv").read_bytes()).hexdigest(),
           "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, open(case / ".export_complete", "w"))
PY
echo "$CASE"
