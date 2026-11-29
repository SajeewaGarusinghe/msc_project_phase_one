#!/usr/bin/env bash
# Dose-rule probes (decisions log 2026-11-29, "Dose-rule probes: the statistic and design, fixed
# before any probe"): for one stress type, one incident-format probe per target service at one
# worker count, exported, then the pre-registered decision over every probe of the type so far.
#   dose_probes.sh TYPE [--workers N]      TYPE in cpu | mem | disk | socket
#   --workers N   a ladder step (1, 2, 4, 8); default: the committed dose of the type's template
# Per service (checkoutservice, currencyservice): capture_incident.sh TYPE SVC --workers N
# --label dose_probe/TYPE-SVC-wN, then export_case.sh to
# $OUT/cases/trackb-ob/dose_probe/TYPE-SVC-wN/1; on export exit 3 (invalid, decision 2) the probe is
# re-run once with RERUN_OF / RERUN_INDEX=1; invalid twice is recorded and the decision treats the
# step as missing. One probe per (type, service, dose): an existing probe case is skipped; a label
# with an earlier attempt in the ledger (dose_probe/attempts.jsonl) and no case is refused unless
# DOSE_PROBE_RETRY=1 (recorded). Any other capture or export failure stops the script.
# Finally `python -m provrca_bench.trackb.dose_rule decide` over every probe case of TYPE prints
# the increments and the decision (JSON; also written to dose_probe/decision-TYPE.json).
# The cluster lock is taken only by capture_incident.sh (run_capture); this script never locks,
# so another lock holder can run between the two probes; export_case.sh reads Prometheus only.
. "$(dirname "$0")/lib.sh"
usage() { echo "usage: dose_probes.sh cpu|mem|disk|socket [--workers N]" >&2; exit 2; }
[ $# -ge 1 ] || usage
TYPE=$1; shift
case $TYPE in cpu|mem|disk|socket) ;; *) usage ;; esac
WORKERS=""
while [ $# -gt 0 ]; do
  case $1 in --workers) [ $# -ge 2 ] || usage; WORKERS=$2; shift 2 ;; *) usage ;; esac
done
COMMITTED=$("$PY" -m provrca_bench.trackb.dose_rule committed --fault "$TYPE")
W=${WORKERS:-$COMMITTED}
case $W in 1|2|4|8) ;; *) echo "--workers $W is not on the ladder 1, 2, 4, 8" >&2; exit 2 ;; esac
need_cluster
PD="$OUT/cases/trackb-ob/dose_probe"; mkdir -p "$PD"
LEDGER="$PD/attempts.jsonl"
S="$(dirname "$0")"
ledger() {   # LABEL STAGE RC [RAW] [RERUN_INDEX]
  python3 -c 'import json,sys,time; a=sys.argv[1:]; print(json.dumps({"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "label": a[0], "stage": a[1], "rc": int(a[2]), "raw": a[3] if len(a) > 3 and a[3] else None, "rerun_index": int(a[4]) if len(a) > 4 else 0}))' \
    "$@" >> "$LEDGER"
}

probe() {   # SVC: capture + export, re-run once on an invalid export
  local svc=$1 label="dose_probe/$TYPE-$1-w$W" case="$PD/$TYPE-$1-w$W/1" raw rc idx
  if [ -f "$case/inject_time.txt" ]; then log "$label exists ($case): skipped (one probe per type, service, dose)"; return 0; fi
  if [ -f "$LEDGER" ] && grep -qF "\"label\": \"$label\"" "$LEDGER"; then
    [ "${DOSE_PROBE_RETRY:-0}" = 1 ] || { echo "$label has earlier attempts in $LEDGER and no case; refusing (DOSE_PROBE_RETRY=1 to retry, recorded)" >&2; exit 1; }
    ledger "$label" retry_override 0
  fi
  local rerun_of=""
  for idx in 0 1; do
    log "probe $label (run $idx)"
    rc=0
    raw=$(RERUN_OF=$rerun_of RERUN_INDEX=$idx "$S/capture_incident.sh" "$TYPE" "$svc" --workers "$W" --label "$label" | tail -n 1) || rc=$?
    if [ "$rc" != 0 ] || [ ! -f "$raw/window.json" ]; then
      [ "$rc" != 0 ] || rc=1     # exit 0 without a capture dir counts as a failure
      ledger "$label" capture "$rc" "$raw" "$idx"
      echo "capture failed for $label (rc $rc); stopping" >&2; exit 1
    fi
    ledger "$label" capture 0 "$raw" "$idx"
    rc=0
    "$S/export_case.sh" "$raw" "$case" > "$raw/export.log" 2>&1 || rc=$?
    ledger "$label" export "$rc" "$raw" "$idx"
    case $rc in
      0) log "$label exported: $case"; return 0 ;;
      3) echo "$label invalid (decision 2): $(tail -n 3 "$raw/export.log")" >&2; rerun_of=$raw ;;
      *) echo "export failed for $label (rc $rc; $raw/export.log); stopping" >&2; exit 1 ;;
    esac
  done
  echo "$label invalid twice: recorded; the decision treats this step as missing" >&2
  return 0
}

for svc in checkoutservice currencyservice; do probe "$svc"; done

shopt -s nullglob
CASES=()
for c in "$PD/$TYPE"-*-w*/1; do [ -f "$c/inject_time.txt" ] && CASES+=("$c"); done
"$PY" -m provrca_bench.trackb.dose_rule decide --type "$TYPE" "${CASES[@]}" | tee "$PD/decision-$TYPE.json"
