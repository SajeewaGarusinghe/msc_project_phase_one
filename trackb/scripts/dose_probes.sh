#!/usr/bin/env bash
# Dose-rule probes (decisions log 2026-11-29, "Dose-rule probes: the statistic and design, fixed
# before any probe", with its same-day amendment): for one stress type, one incident-format probe per
# target service at one worker count, exported, then the pre-registered decision over every
# complete probe of the type.
#   dose_probes.sh TYPE [--workers N | --size S]   TYPE in cpu | mem | disk | socket
#   --workers N   cpu, disk, socket: a ladder step (1, 2, 4, 8)
#   --size S      mem only: a ladder step (64MB, 128MB, 192MB, 212MB at workers 1), since the
#                 2026-12-04 amendment -- memStress's `size` is the total split across workers, so
#                 the worker ladder cannot reach either RE2 range (decisions log 4 Dec).
#   Default: the current decision's next step (the committed dose first). A step other than the
#   decision's next one is refused unless DOSE_PROBE_OVERRIDE="<reason>" (recorded in the ledger;
#   inc7 review A4) -- that override is for the ORDER of steps, never for a dose off the ladder.
# Per service (checkoutservice, currencyservice), by the label's state (`dose_rule probe-state`,
# from the ledger dose_probe/attempts.jsonl and CASE/.export_complete; inc7 review R3, A3):
#   complete       skipped (CASE/.export_complete names the RAW of a ledger export rc 0)
#   invalid_twice  skipped; the decision records the step as missing (R4)
#   export_due     the last capture is exported (a runner stopped between capture and export)
#   todo/rerun_due capture_incident.sh TYPE SVC --workers N|--size S --label dose_probe/TYPE-SVC-STEP (RAW set
#                  by INCIDENT_RAW), then export_case.sh to
#                  $OUT/cases/trackb-ob/dose_probe/TYPE-SVC-wN/1; export exit 3 (invalid) -> re-run
#                  once with RERUN_OF / RERUN_INDEX=1. Every label, glob and ladder comes from
#                  `dose_rule step`: the shell spells none of them (size-ladder review, change 3).
#   failed         refused unless DOSE_PROBE_RETRY=1 (recorded as retry_override)
# A capture that fails before INJECT (lock busy, inotify, START gate, ...: no `inject_reached` in
# its stress-actions.jsonl) is logged as stage "preflight", never an attempt, and the script stops;
# a capture failing after INJECT is a failed attempt and the script stops.
# Finally `python -m provrca_bench.trackb.dose_rule decide` (with the ledger) prints the increments
# and the decision (JSON; also dose_probe/decision-TYPE.json).
# The cluster lock is taken only by capture_incident.sh (run_capture); this script never locks,
# so another lock holder can run between the two probes; export_case.sh reads Prometheus only.
. "$(dirname "$0")/lib.sh"
usage() { echo "usage: dose_probes.sh cpu|disk|socket [--workers N] | mem [--size S]" >&2; exit 2; }
[ $# -ge 1 ] || usage
TYPE=$1; shift
case $TYPE in cpu|mem|disk|socket) ;; *) usage ;; esac
STEP_ARG=""; STEP_FLAG=""
while [ $# -gt 0 ]; do
  case $1 in
    --workers) [ $# -ge 2 ] || usage; STEP_ARG=$2; STEP_FLAG=workers; shift 2 ;;
    --size)    [ $# -ge 2 ] || usage; STEP_ARG=$2; STEP_FLAG=size;    shift 2 ;;
    *) usage ;;
  esac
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
# every label, glob and ladder comes from `dose_rule step`, never from a literal here: the mem type
# steps on size (`-s64MB`), the others on workers (`-w2`), and a hard-coded `-w` glob would make a
# finished mem probe invisible to `decision()` without any error (inc7/size-ladder review, change 3).
step_kind() { "${DR[@]}" step --type "$TYPE" --kind; }
step_label() { "${DR[@]}" step --type "$TYPE" --format "$1"; }
step_committed() { "${DR[@]}" step --type "$TYPE" --committed; }
step_on_ladder() { "${DR[@]}" step --type "$TYPE" --check "$1"; }      # prints the step, exits 2 if off-ladder
probe_label() { "${DR[@]}" step --type "$TYPE" --label-of "$1" "$2"; }
# K43: the glob must NOT be inside the quotes. A `*` that arrives through a quoted parameter
# expansion is not a pattern character, so `"$PD/$g"/1` was one literal word that cannot exist and
# `nullglob` never applied -- every finished probe was invisible to `decision()`, for every type,
# with exit 0 and no error. `"$PD"/$g/1` quotes the path and leaves the pattern bare; bash sorts
# the result, so the written decision is reproducible. `return 0` because the body's last command
# is a test: without it the function returns 1 whenever the last-sorted probe dir lacks the marker
# (an interrupted probe), which under lib.sh's `set -e` would abort any caller that is not a
# process substitution.
cases_of_type() { shopt -s nullglob; local g c; g=$("${DR[@]}" step --type "$TYPE" --glob)
  for c in "$PD"/$g/1; do [ -f "$c/.export_complete" ] && echo "$c"; done; return 0; }
decision() { mapfile -t CS < <(cases_of_type); "${DR[@]}" decide --type "$TYPE" --ledger "$LEDGER" --probe-root "$PD" "${CS[@]}"; }
field() { python3 -c 'import json,sys; v=json.load(sys.stdin)["decision"].get(sys.argv[1]); print("" if v is None else v)' "$1"; }

DEC=$(decision)
NEXT=$(echo "$DEC" | field next_probe); STATUS=$(echo "$DEC" | field status)
KIND=$(step_kind)
if [ -n "$STEP_FLAG" ] && [ "$STEP_FLAG" != "$KIND" ]; then
  echo "$TYPE steps on $KIND: use --$KIND, not --$STEP_FLAG" >&2; exit 2
fi
if [ -z "$STEP_ARG" ]; then
  [ "$STATUS" = pending ] || { echo "decision is '$STATUS': no probe due" >&2; echo "$DEC"; exit 0; }
  W=$NEXT
else
  W=$STEP_ARG
fi
# the ladder is a CLOSED set: DOSE_PROBE_OVERRIDE below lets an operator take a step out of ORDER,
# never a dose off the ladder (decisions log 4 Dec; size-ladder review Q2). Checked before anything runs.
W=$(step_on_ladder "$W") || exit 2
WLAB=$(step_label "$W")          # the label form: w2 / s64MB
WLAB_PLAIN=${WLAB#s}; WLAB_PLAIN=${WLAB_PLAIN#w}   # what capture_incident.sh's --size/--workers take
if [ "$STATUS" != pending ] || [ "$NEXT" != "$W" ]; then
  [ -n "${DOSE_PROBE_OVERRIDE:-}" ] || { echo "$WLAB is off-rule (decision '$STATUS', next step '${NEXT:-none}'); refusing (DOSE_PROBE_OVERRIDE=\"<reason>\" to run it, recorded)" >&2; exit 1; }
  for svc in checkoutservice currencyservice; do
    ledger "$(probe_label "$svc" "$W")" override 0 "" 0 "$DOSE_PROBE_OVERRIDE (decision $STATUS, next ${NEXT:-none})"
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
  local svc=$1 label case st state raw rc idx rerun_of
  label=$(probe_label "$1" "$W"); case="$PD/${label#dose_probe/}/1"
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
    if [ "$KIND" = size ]; then STEP_OPT=(--size "$WLAB_PLAIN"); else STEP_OPT=(--workers "$W"); fi
    INCIDENT_RAW=$raw RERUN_OF=$rerun_of RERUN_INDEX=$idx "$S/capture_incident.sh" "$TYPE" "$svc" "${STEP_OPT[@]}" --label "$label" > "$raw.stdout" || rc=$?
    # two different things reject a capture here, and the ledger used to write rc 1 for both, so the
    # record could not say which (4 Dec: an hour went into not establishing it). Say which, and keep
    # the capture's real exit status rather than the substituted 1.
    last=$(tail -n 1 "$raw.stdout" 2>/dev/null || true)
    why=""
    [ "$rc" = 0 ] || why="exit_$rc"
    [ "$last" = "$raw" ] || why="${why:+$why,}stdout_tail=${last:-<empty>}"
    if [ -n "$why" ]; then
      [ "$rc" != 0 ] || rc=1
      if [ -f "$raw/stress-actions.jsonl" ] && grep -q '"action": "inject_reached"' "$raw/stress-actions.jsonl"; then
        ledger "$label" capture "$rc" "$raw" "$idx" "$why"
        echo "capture failed after INJECT for $label ($why): a failed attempt; stopping" >&2
      else
        ledger "$label" preflight "$rc" "$raw" "$idx" "$why"
        echo "capture refused before INJECT for $label ($why): not an attempt; stopping" >&2
      fi
      exit 1
    fi
    ledger "$label" capture 0 "$raw" "$idx"
    export_one "$label" "$raw" "$case" "$idx" || true
  done
}

for svc in checkoutservice currencyservice; do probe "$svc"; done
decision | tee "$PD/decision-$TYPE.json"
