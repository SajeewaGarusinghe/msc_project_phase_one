#!/usr/bin/env bash
# G1-T4, pre-conversion equivalence (increment 6; review change 7, decision D6). Offline: reads
# captured files only; never touches the cluster.
#
# For each stream, ProvRCA (chain.judge_spans, config/provrca/track-b.json, the closed Track B
# sender map) judges
#   live:      the collector's raw OTLP/JSON, read by trackb.live_reader (independent parser);
#   converted: the case's traces.csv (rcaeval-convert traces -> trackb.add_sender), read as the
#              runner reads a task view (export.py hard-links traces.csv into it unchanged);
# and the verdicts are compared per spanID on (verdict, reason, detail). Span counts must be
# equal; duplicate span ids are reported (an attack class), never dropped.
#
#   g1_t4_equivalence.sh [LABEL=OTLP[:TRACES_CSV|:convert|:live] ...]
#     TRACES_CSV  compare with that converted case
#     convert     no case exists: build traces.csv in the run dir the way export_case.sh does
#                 (rcaeval-convert traces, then trackb.add_sender), then compare
#     live        live side only
# With no arguments: the clean baseline, the G1-T1 capture (converted here) and the
# payment-OOM capture. Writes $OUT/g1t4-<ts>/g1_t4.json; prints it; exit 0 on pass.
set -euo pipefail
TRACKB="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$TRACKB/.." && pwd)"
PY=${PY:-$REPO/.venv/bin/python}
CONVERT=${CONVERT:-$REPO/.venv/bin/rcaeval-convert}
OUT=${OUT:-$TRACKB/out}
RUN="$OUT/g1t4-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
log() { printf '\n=== %s\n' "$*" >&2; }

if [ $# -eq 0 ]; then
  set -- \
    "clean_baseline_1=$OUT/capture-20261129T051906Z/otlp-traces.jsonl:$OUT/cases/trackb-ob/clean_baseline/1/traces.csv" \
    "g1t1_20261129T055434Z=$OUT/g1t1-20261129T055434Z/otlp-traces.jsonl:convert" \
    "clean_baseline_payment_oom_1=$OUT/capture-20261129T090007Z/otlp-traces.jsonl:$OUT/cases/trackb-ob/clean_baseline_payment_oom/1/traces.csv"
fi

PARTS=()
for spec in "$@"; do
  label=${spec%%=*}; rest=${spec#*=}
  otlp=${rest%%:*}; side=${rest#*:}; [ "$side" = "$rest" ] && side=live
  sha256sum "$otlp" >> "$RUN/SHA256SUMS"
  args=(--otlp "$otlp" --label "$label")
  case "$side" in
    live) ;;
    convert)
      log "$label: converting in $RUN/$label-case (rcaeval-convert traces, add_sender)"
      mkdir -p "$RUN/$label-case"
      "$CONVERT" traces "$otlp" --out "$RUN/$label-case" >&2
      if "$PY" -m provrca_bench.trackb.add_sender "$RUN/$label-case" "$otlp" \
           > "$RUN/$label-add_sender.json" 2> "$RUN/$label-add_sender.err"; then
        args+=(--traces "$RUN/$label-case/traces.csv")
      else
        log "$label: add_sender refused the stream (see $label-add_sender.err); live side only"
        cat "$RUN/$label-add_sender.err" >&2
      fi ;;
    *) sha256sum "$side" >> "$RUN/SHA256SUMS"; args+=(--traces "$side") ;;
  esac
  log "$label"
  "$PY" -m provrca_bench.trackb.live_reader "${args[@]}" --out "$RUN/$label.json" > /dev/null || true
  PARTS+=("$RUN/$label.json")
done

"$PY" - "$RUN/g1_t4.json" "${PARTS[@]}" <<'EOF'
import json, sys
out, parts = sys.argv[1], [json.load(open(p)) for p in sys.argv[2:]]
compared = [p for p in parts if p["result"] != "live_only"]
ok = bool(compared) and all(p["result"] == "pass" for p in compared)
res = {"test": "G1-T4 pre-conversion equivalence (not online judging; decision D6)",
       "result": "pass" if ok else "fail",
       "summary": [{"label": p["label"], "result": p["result"],
                    **({"otlp_spans": p["span_counts"]["otlp_spans"],
                        "traces_rows": p["span_counts"]["traces_rows"],
                        "identical": p["equivalence"]["identical"],
                        "mismatched": p["equivalence"]["mismatched"],
                        "only_live": p["equivalence"]["only_live"],
                        "only_converted": p["equivalence"]["only_converted"]}
                       if "span_counts" in p else {"otlp_spans": p["otlp_stats"]["spans"]}),
                    "duplicate_ids": p["duplicates_live"]["ids"],
                    "duplicate_ids_different_senders": p["duplicates_live"]["ids_different_senders"]}
                   for p in parts],
       "streams": parts}
open(out, "w").write(json.dumps(res, indent=1) + "\n")
print(json.dumps(res, indent=1))
sys.exit(0 if ok else 1)
EOF
