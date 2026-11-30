#!/usr/bin/env bash
# Dose-rule probes (decisions log 2026-11-29, "Dose-rule probes: the statistic and design, fixed
# before any probe", with its same-day amendment): for one stress type, one incident-format probe per
# target service at one worker count, exported, then the pre-registered decision over every
# complete probe of the type.
#   dose_probes.sh TYPE [--workers N]      TYPE in cpu | mem | disk | socket
#   --workers N   a ladder step (1, 2, 4, 8); default: the current decision's next step (the
#                 committed dose first). A step other than the decision's next one is refused
#                 unless DOSE_PROBE_OVERRIDE="<reason>" (recorded in the ledger; inc7 review A4).
# Per service (checkoutservice, currencyservice), by the label's state (`dose_rule probe-state`,
# from the ledger dose_probe/attempts.jsonl and CASE/.export_complete; inc7 review R3, A3):
#   complete       skipped (CASE/.export_complete names the RAW of a ledger export rc 0)
#   invalid_twice  skipped; the decision records the step as missing (R4)
#   export_due     the last capture is exported (a runner stopped between capture and export)
#   todo/rerun_due capture_incident.sh TYPE SVC --workers N --label dose_probe/TYPE-SVC-wN (RAW set
#                  by INCIDENT_RAW), then export_case.sh to
#                  $OUT/cases/trackb-ob/dose_probe/TYPE-SVC-wN/1; export exit 3 (invalid) -> re-run
#                  once with RERUN_OF / RERUN_INDEX=1
#   failed         refused unless DOSE_PROBE_RETRY=1 (recorded as retry_override)
# A capture that fails before INJECT (lock busy, inotify, START gate, ...: no `inject_reached` in
# its stress-actions.jsonl) is logged as stage "preflight", never an attempt, and the script stops;
# a capture failing after INJECT is a failed attempt and the script stops.
# Finally `python -m provrca_bench.trackb.dose_rule decide` (with the ledger) prints the increments
# and the decision (JSON; also dose_probe/decision-TYPE.json).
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
need_cluster
PD="$OUT/cases/trackb-ob/dose_probe"; mkdir -p "$PD"
LEDGER="$PD/attempts.jsonl"; touch "$LEDGER"
S="$(dirname "$0")"
DR=("$PY" -m provrca_bench.trackb.dose_rule)
ledger() {   # LABEL STAGE RC [RAW] [RERUN_INDEX] [NOTE]
  python3 -c 'import json,sys,time; a=sys.argv[1:]; print(json.dumps({"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "label": a[0], "stage": a[1], "rc": int(a[2]), "raw": a[3] if len(a) > 3 and a[3] else None, "rerun_index": int(a[4]) if len(a) > 4 and a[4] else 0, "note": a[5] if len(a) > 5 else None}))' \
    "$@" >> "$LEDGER"
}
cases_of_type() { shopt -s nullglob; local c; for c in "$PD/$TYPE"-*-w*/1; do [ -f "$c/.export_complete" ] && echo "$c"; done; }
decision() { mapfile -t CS < <(cases_of_type); "${DR[@]}" decide --type "$TYPE" --ledger "$LEDGER" --probe-root "$PD" "${CS[@]}"; }
field() { python3 -c 'import json,sys; v=json.load(sys.stdin)["decision"].get(sys.argv[1]); print("" if v is None else v)' "$1"; }

DEC=$(decision)
NEXT=$(echo "$DEC" | field next_probe); STATUS=$(echo "$DEC" | field status)
if [ -z "$WORKERS" ]; then
  [ "$STATUS" = pending ] || { echo "decision is '$STATUS': no probe due" >&2; echo "$DEC"; exit 0; }
  W=$NEXT
else
  W=$WORKERS
fi
case $W in 1|2|4|8) ;; *) echo "--workers $W is not on the ladder 1, 2, 4, 8" >&2; exit 2 ;; esac
if [ "$STATUS" != pending ] || [ "$NEXT" != "$W" ]; then
  [ -n "${DOSE_PROBE_OVERRIDE:-}" ] || { echo "w$W is off-rule (decision '$STATUS', next step '${NEXT:-none}'); refusing (DOSE_PROBE_OVERRIDE=\"<reason>\" to run it, recorded)" >&2; exit 1; }
  for svc in checkoutservice currencyservice; do
    ledger "dose_probe/$TYPE-$svc-w$W" override 0 "" 0 "$DOSE_PROBE_OVERRIDE (decision $STATUS, next ${NEXT:-none})"
  done
fi

export_one() {   # LABEL RAW CASE IDX -> 0 done, 3 invalid; stops otherwise
  local rc=0
  "$S/export_case.sh" "$2" "$3" > "$2/export.log" 2>&1 || rc=$?
  ledger "$1" export "$rc" "$2" "$4"
  case $rc in
    0) log "$1 exported: $3"; return 0 ;;
    3) echo "$1 invalid: $(tail -n 3 "$2/export.log")" >&2; return 3 ;;
    *) echo "export failed for $1 (rc $rc; $2/export.log); stopping" >&2; exit 1 ;;
  esac
}

probe() {   # SVC
  local svc=$1 label="dose_probe/$TYPE-$1-w$W" case="$PD/$TYPE-$1-w$W/1" st state raw rc idx rerun_of
  while :; do
    st=$("${DR[@]}" probe-state --label "$label" --case "$case" --ledger "$LEDGER")
    state=$(echo "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
    case $state in
      complete) log "$label complete: skipped"; return 0 ;;
      invalid_twice) log "$label invalid twice: recorded, the decision treats the step as missing"; return 0 ;;
      failed)
        [ "${DOSE_PROBE_RETRY:-0}" = 1 ] || { echo "$label has a failed attempt ($st); refusing (DOSE_PROBE_RETRY=1 to retry, recorded)" >&2; exit 1; }
        ledger "$label" retry_override 0; DOSE_PROBE_RETRY=0; continue ;;
      export_due)
        raw=$(echo "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin)["raw"])')
        idx=$(echo "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("rerun_index", 0))')
        export_one "$label" "$raw" "$case" "$idx" || true; continue ;;
      todo|rerun_due) ;;
      *) echo "unknown state $state" >&2; exit 1 ;;
    esac
    idx=$(echo "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("rerun_index", 0))')
    rerun_of=$(echo "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("rerun_of") or "")')
    raw="$OUT/capture-$(date -u +%Y%m%dT%H%M%SZ)-$(echo "$label" | tr '/' '_')"
    log "probe $label (run $idx)"
    rc=0
    INCIDENT_RAW=$raw RERUN_OF=$rerun_of RERUN_INDEX=$idx "$S/capture_incident.sh" "$TYPE" "$svc" --workers "$W" --label "$label" > "$raw.stdout" || rc=$?
    if [ "$rc" != 0 ] || [ "$(tail -n 1 "$raw.stdout")" != "$raw" ]; then
      [ "$rc" != 0 ] || rc=1
      if [ -f "$raw/stress-actions.jsonl" ] && grep -q '"action": "inject_reached"' "$raw/stress-actions.jsonl"; then
        ledger "$label" capture "$rc" "$raw" "$idx"
        echo "capture failed after INJECT for $label (rc $rc): a failed attempt; stopping" >&2
      else
        ledger "$label" preflight "$rc" "$raw" "$idx"
        echo "capture refused before INJECT for $label (rc $rc): not an attempt; stopping" >&2
      fi
      exit 1
    fi
    ledger "$label" capture 0 "$raw" "$idx"
    export_one "$label" "$raw" "$case" "$idx" || true
  done
}

for svc in checkoutservice currencyservice; do probe "$svc"; done
decision | tee "$PD/decision-$TYPE.json"
