#!/usr/bin/env bash
# G1-T4, pre-conversion equivalence (increment 6; review change 7, decision D6; hardened after the
# increments 5-6 post-build review, points 4-6). Offline: reads captured files only; never touches
# the cluster (no kubectl at all).
#
# What it is: trackb.live_reader is an independent implementation of a shared specification
# (RCAEval's converter definitions). It guards against parsing and conversion bugs, not against a
# lossy specification: what the shared definitions drop is dropped on both sides alike.
#
# For each stream, ProvRCA (chain.judge_spans, config/provrca/track-b.json, the closed Track B
# sender map) judges
#   live:      the collector's raw OTLP/JSON, read by trackb.live_reader;
#   converted: the case's traces.csv (rcaeval-convert traces -> trackb.add_sender), read as the
#              runner reads a task view (export.py hard-links traces.csv into it unchanged);
# and the FULL judged record is compared per spanID (verdict, reason, detail, r1_*, r2_*, route,
# role, tier, partner, server/client duration and code), with differences reported per field.
# Span counts must be equal; duplicate span ids are reported (an attack class), never dropped.
# Each compared stream also runs the in-memory negative controls (one pair's server statusCode,
# client statusCode, server duration altered; each must be detected and name its field) and the
# raw-field diagnostics (OTLP kind vs inferred role, status ERROR vs gRPC code, scope containers;
# reported, never failing).
#
#   g1_t4_equivalence.sh [LABEL=OTLP[:TRACES_CSV|:convert|:live] ...]
#     TRACES_CSV  compare with that converted case
#     convert     no case exists: build traces.csv in the run dir the way export_case.sh does
#                 (rcaeval-convert traces, then trackb.add_sender), then compare
#     live        live side only
# With no arguments, SET picks the streams (default all):
#   SET=earlier  the clean baseline, the G1-T1 capture (converted here), the payment-OOM capture
#   SET=stress   every trackb-ob case among clean_baseline/2 and stress_*/1 that exists now. Its raw
#                capture is the dir whose export.log ends with the case path (export_case.sh's
#                last line, so the export finished). A case without one is judged live only if a
#                raw dir can still be found, else listed as skipped. Nothing waits for a capture.
#   SET=all      both
# Writes $OUT/g1t4-<ts>/g1_t4.json; prints it; exit 0 on pass.
set -euo pipefail
TRACKB="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$TRACKB/.." && pwd)"
PY=${PY:-$REPO/.venv/bin/python}
CONVERT=${CONVERT:-$REPO/.venv/bin/rcaeval-convert}
OUT=${OUT:-$TRACKB/out}
SET=${SET:-all}
RUN="$OUT/g1t4-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
log() { printf '\n=== %s\n' "$*" >&2; }
log "G1-T4: an independent implementation of a shared specification (RCAEval's converter definitions); guards against parsing and conversion bugs, not against a lossy specification"

# the raw capture dir whose export.log names CASE as its last line (export finished), or nothing
raw_of_case() {
  local case want f
  case=$(realpath -m "$1")
  for f in "$OUT"/*/export.log; do
    [ -f "$f" ] || continue
    want=$(tail -n 1 "$f" 2>/dev/null || true)
    [ -n "$want" ] && [ "$(realpath -m "$want")" = "$case" ] && { dirname "$f"; return 0; }
  done
  return 1
}
# any raw dir whose export.log mentions CASE at all (export started, maybe failed)
raw_of_case_started() {
  grep -lsF "$1" "$OUT"/*/export.log 2>/dev/null | head -1 | xargs -r dirname
}

SKIPPED=()
if [ $# -eq 0 ]; then
  if [ "$SET" = all ] || [ "$SET" = earlier ]; then
    set -- \
      "clean_baseline_1=$OUT/capture-20261129T051906Z/otlp-traces.jsonl:$OUT/cases/trackb-ob/clean_baseline/1/traces.csv" \
      "g1t1_20261129T055434Z=$OUT/g1t1-20261129T055434Z/otlp-traces.jsonl:convert" \
      "clean_baseline_payment_oom_1=$OUT/capture-20261129T090007Z/otlp-traces.jsonl:$OUT/cases/trackb-ob/clean_baseline_payment_oom/1/traces.csv"
  fi
  if [ "$SET" = all ] || [ "$SET" = stress ]; then
    C="$OUT/cases/trackb-ob"
    for case in "$C/clean_baseline/2" "$C"/stress_*/1; do
      [ -d "$case" ] || continue
      label=$(echo "${case#"$C"/}" | tr '/' '_')
      if raw=$(raw_of_case "$case") && [ -f "$raw/otlp-traces.jsonl" ] && [ -f "$case/traces.csv" ]; then
        set -- "$@" "$label=$raw/otlp-traces.jsonl:$case/traces.csv"
      elif raw=$(raw_of_case_started "$case") && [ -n "$raw" ] && [ -f "$raw/otlp-traces.jsonl" ]; then
        log "$label: export of $case did not finish (see $raw/export.log); live side only"
        set -- "$@" "$label=$raw/otlp-traces.jsonl:live"
      else
        log "$label: no raw capture found for $case; skipped"
        SKIPPED+=("$label")
      fi
    done
  fi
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
        args+=(--traces "$RUN/$label-case/traces.csv" --negative-controls)
      else
        log "$label: add_sender refused the stream (see $label-add_sender.err); live side only"
        cat "$RUN/$label-add_sender.err" >&2
      fi ;;
    *) sha256sum "$side" >> "$RUN/SHA256SUMS"; args+=(--traces "$side" --negative-controls) ;;
  esac
  log "$label"
  "$PY" -m provrca_bench.trackb.live_reader "${args[@]}" --out "$RUN/$label.json" > /dev/null || true
  PARTS+=("$RUN/$label.json")
done

"$PY" - "$RUN/g1_t4.json" "$(IFS=,; echo "${SKIPPED[*]:-}")" "${PARTS[@]}" <<'EOF'
import json, sys
out, skipped, parts = sys.argv[1], [s for s in sys.argv[2].split(",") if s], \
    [json.load(open(p)) for p in sys.argv[3:]]
compared = [p for p in parts if p["result"] != "live_only"]
ok = bool(compared) and all(p["result"] == "pass" for p in compared)


def one(p):
    d = p["raw_diagnostics"]
    s = {"label": p["label"], "result": p["result"], "fail_reasons": p.get("fail_reasons", [])}
    if "span_counts" in p:
        e = p["equivalence"]
        s.update(otlp_spans=p["span_counts"]["otlp_spans"], traces_rows=p["span_counts"]["traces_rows"],
                 identical=e["identical"], mismatched=e["mismatched"], only_live=e["only_live"],
                 only_converted=e["only_converted"],
                 fields_differing={f: e["field_differences"][f]["differ"] for f in e["fields_differing"]},
                 verdict_key_mismatched=e["verdict_key_mismatched"])
        cov = e["live_rule_coverage"]
        nc = p.get("negative_controls") or {}
        s["negative_controls"] = {"ok": nc.get("ok"), "route": (nc.get("target") or {}).get("route"),
                                  **{c["control"]: {"detected": c["detected"],
                                                    "fields": c["fields_differing"],
                                                    "old_check_would_see_it": c["would_old_check_see_it"]}
                                     for c in nc.get("controls", [])}}
    else:
        s["otlp_spans"] = p["otlp_stats"]["spans"]
        cov = p["live_rule_coverage"]
    s["coverage"] = {k: cov[k] for k in ("pairs", "pairs_server_code_nonzero",
                                         "pairs_client_code_nonzero", "r1", "r2")}
    s["duplicate_ids"] = p["duplicates_live"]["ids"]
    s["duplicate_ids_different_senders"] = p["duplicates_live"]["ids_different_senders"]
    k, st = d["kind_role_inconsistent"], d["status_vs_grpc_code"]
    s["raw_diagnostics_not_failing"] = {
        "server_role_kind_not_server": k["server_role_kind_not_server"],
        "client_role_kind_not_client": k["client_role_kind_not_client"],
        "error_status_grpc_code_0": st["error_status_grpc_code_0"],
        "unset_or_ok_status_grpc_code_nonzero": st["unset_or_ok_status_grpc_code_nonzero"],
        "resources_by_scope_container": p["otlp_stats"]["resources_by_scope_container"]}
    return s


res = {"test": "G1-T4 pre-conversion equivalence (not online judging; decision D6)",
       "what": "an independent implementation of a shared specification (RCAEval's converter "
               "definitions): guards against parsing and conversion bugs, not against a lossy "
               "specification",
       "compared": "full judged record per spanID; negative controls on statusCode (server, "
                   "client) and duration; raw-field diagnostics reported, not failing",
       "result": "pass" if ok else "fail",
       "skipped": skipped,
       "summary": [one(p) for p in parts],
       "streams": parts}
open(out, "w").write(json.dumps(res, indent=1) + "\n")
print(json.dumps(res, indent=1))
sys.exit(0 if ok else 1)
EOF
