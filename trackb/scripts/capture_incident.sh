#!/usr/bin/env bash
# Increment 7: one incident-format capture (plan section 6; decisions log "Incident validity rules
# for Track B" and "Dose-rule probes"), used for the 30 incidents and the dose-rule probes.
#   capture_incident.sh FAULT TARGET [--workers N] [--label LABEL]
#   FAULT in cpu | mem | disk | socket | delay | loss; TARGET an OB `app` label (server container).
# Through lib_capture.sh:run_capture: fresh start of all 11 deployments, START gate, 720 s pre,
# the fault for FAULT_S = 700 s from the nominal inject time, the post window to 720 s, then the
# log/trace export. window.json declares the fault (FAULT_TYPE / FAULT_TARGET / FAULT_DURATION), so
# export_case.sh takes inject_time from the fault check and applies the validity rules.
#   cpu, mem      StressChaos from chaos/templates/FAULT.yaml; --workers N replaces only the
#                 stressor's worker count (the dose ladder), every other parameter as committed
#   delay, loss   NetworkChaos from the template; no workers
#     applied at INJECT (issue time recorded), the fault process checked (chaos_process_check:
#     fault_check.py, `issued` passed), deleted at its start + FAULT_S (at once if the check
#     failed); the chaos `duration` (FAULT_S) is the dead-man switch, an EXIT trap deletes it too
#   every type    the target's server containerStatuses polled every 5 s from INJECT - lead to
#                 the fault end + 60 s (target-status.jsonl); a restart/OOMKill in the fault
#                 window makes export_case.sh refuse the capture as invalid (exit 3)
#   disk, socket  the scripted injector (fault_inject_stressng; Chaos Mesh 2.8.8 drops
#                 stressngStressors): preflight INJECT_LEAD = 60 s before INJECT, exec at INJECT,
#                 --workers N passed to the injector
# The action log is stress.json (plan + window + stress-actions.jsonl; plan has fault, target,
# workers, label). After the log export, the faulted deployment is rolled (recorded only: the next
# capture's fresh start restarts everything anyway), then `finish` runs the fault-process check;
# a failing or missing check exits 1 (no RAW line). RERUN_OF / RERUN_INDEX pass to window.json.
# The cluster lock is taken by run_capture (and reused by the injector through `cluster_lock nested`).
# Output: the raw capture dir on the last stdout line, like capture_clean.sh.
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/lib_capture.sh"
usage() { echo "usage: capture_incident.sh FAULT TARGET [--workers N] [--label LABEL]" >&2; exit 2; }
[ $# -ge 2 ] || usage
FAULT=$1; TARGET=$2; shift 2
WORKERS=""; LABEL=""
while [ $# -gt 0 ]; do
  case $1 in
    --workers) [ $# -ge 2 ] || usage; WORKERS=$2; shift 2 ;;
    --label) [ $# -ge 2 ] || usage; LABEL=$2; shift 2 ;;
    *) usage ;;
  esac
done
case $FAULT in cpu|mem|disk|socket|delay|loss) ;; *) echo "unknown fault $FAULT" >&2; usage ;; esac
case $TARGET in adservice|cartservice|checkoutservice|currencyservice|emailservice|frontend|paymentservice|productcatalogservice|recommendationservice|shippingservice) ;;
  *) echo "unknown target $TARGET (an OB service with a server container)" >&2; exit 2 ;; esac
if [ -n "$WORKERS" ]; then
  [[ "$WORKERS" =~ ^[1-9][0-9]*$ ]] || { echo "--workers must be a positive integer" >&2; exit 2; }
  case $FAULT in delay|loss) echo "--workers: $FAULT takes no workers" >&2; exit 2 ;; esac
fi
[[ "$LABEL" =~ ^[A-Za-z0-9._/-]*$ ]] || { echo "--label: only [A-Za-z0-9._/-]" >&2; exit 2; }
need_cluster
case $FAULT in delay|loss) need_netchaos ;; esac

# the incident format is fixed (plan section 6; dose-rule entry: fault length 700 s)
PRE=720; POST=720; FAULT_S=700
export FAULT_TYPE=$FAULT FAULT_TARGET=$TARGET FAULT_DURATION=$FAULT_S
STRESS_KIND=""
WINDOW_NOTE="incident-format capture: $FAULT on $TARGET${WORKERS:+ (workers $WORKERS)} for ${FAULT_S}s from the fault-process start${LABEL:+; label $LABEL}; see stress.json"
RAW=$OUT/capture-$(date -u +%Y%m%dT%H%M%SZ)${LABEL:+-$(echo "$LABEL" | tr '/' '_')}
TEMPLATE="$TRACKB/chaos/templates/$FAULT.yaml"
COMMITTED=$("$PY" -m provrca_bench.trackb.dose_rule committed --fault "$FAULT")
EFFECTIVE=${WORKERS:-$COMMITTED}
# the hook starts INJECT_LEAD s early: the target poller needs a baseline before the fault (and the
# injector its preflight); a chaos object is applied at INJECT itself
case $FAULT in disk|socket) INJECTOR=1; INJECT_LEAD=60 ;; *) INJECTOR=0; INJECT_LEAD=20 ;; esac
TARGET_POLL_S=5
NAME="incident-$FAULT-$(echo "$TARGET" | tr -cd 'a-z')"
until_t() { local s=$(( $1 - $(date +%s) )); [ "$s" -gt 0 ] && sleep "$s"; return 0; }

stress_setup() {   # the plan, written before the window opens
  python3 - "$RAW/stress-plan.json" <<PY
import json, sys, hashlib
t = open("$TEMPLATE", "rb").read()
json.dump({"kind": "incident", "fault": "$FAULT", "target": "$TARGET",
           "workers": json.loads("$EFFECTIVE" or "null"), "workers_committed": json.loads("$COMMITTED"),
           "workers_override": "$WORKERS" != "", "label": "$LABEL" or None,
           "fault_duration_s": $FAULT_S, "pre_s": $PRE, "post_s": $POST,
           "tool": "inject_stressng" if $INJECTOR else "chaos-mesh", "inject_lead_s": $INJECT_LEAD,
           "template": "chaos/templates/$FAULT.yaml", "template_sha256": hashlib.sha256(t).hexdigest(),
           "rerun_of": "${RERUN_OF:-}" or None, "rerun_index": int("${RERUN_INDEX:-0}")},
          open(sys.argv[1], "w"), indent=1)
PY
  stress_note plan_written
  if [ "$INJECTOR" = 0 ]; then
    "$PY" -m provrca_bench.trackb.dose_rule template --fault "$FAULT" --name "$NAME" --target "$TARGET" \
      --duration "${FAULT_S}s" ${WORKERS:+--workers "$WORKERS"} > "$RAW/chaos.yaml"
    stress_note chaos_manifest_written '{"manifest": "chaos.yaml"}'
  fi
}

# _target_poll UNTIL (dose-rule entry, amended: a restart or OOMKill of the target container during
# the fault invalidates the capture, every fault type): every TARGET_POLL_S s, the target's server
# containerStatuses (pod, uid, container id, restartCount, lastState terminated) -> target-status.jsonl;
# export_case.sh judges it over the actual fault window (incident_checks target, exit 3 if invalid)
_target_poll() {
  local t
  while [ "$(date +%s)" -le "$1" ]; do
    t=$(date +%s.%N)
    k -n ob get pods -l "app=$TARGET" -o json 2>/dev/null 8>&- \
      | "$PY" -m provrca_bench.trackb.incident_checks target-sample --app "$TARGET" --time "$t" >> "$RAW/target-status.jsonl" 2>/dev/null \
      || echo "{\"t\": $t, \"error\": \"poll failed\"}" >> "$RAW/target-status.jsonl"
    sleep "$TARGET_POLL_S"
  done
}

stress_inject() {
  _target_poll $((INJECT + FAULT_S + 60)) & local TP=$!
  stress_note target_poll_started "{\"until\": $((INJECT + FAULT_S + 60)), \"interval_s\": $TARGET_POLL_S}"
  if [ "$INJECTOR" = 1 ]; then
    # blocks for the fault; the injector execs at INJECT and stops at its start + FAULT_S
    fault_inject_stressng "$FAULT" "$TARGET" "$FAULT_S" ${WORKERS:+--workers "$WORKERS"}
    wait "$TP" || true
    return 0
  fi
  until_t "$INJECT"
  local kind issued started
  kind=$(awk '/^kind:/{print tolower($2); exit}' "$RAW/chaos.yaml")
  issued=$(date +%s.%N)
  k apply -f "$RAW/chaos.yaml" >/dev/null
  stress_note chaos_applied "{\"object\": \"$kind/$NAME\", \"issued\": $issued}"
  if chaos_process_check "$kind" "$NAME" "$issued"; then
    started=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["started"]))' "$RAW/fault-check-$NAME.json")
    until_t $((started + FAULT_S))
  else
    echo "the $FAULT fault process did not run (decision 3); deleting it now" >&2
  fi
  k -n ob get "$kind" "$NAME" -o json > "$RAW/chaos-status-$NAME-final.json" 2>/dev/null || true
  k delete -f "$RAW/chaos.yaml" --ignore-not-found --wait=true >/dev/null || true
  stress_note chaos_deleted "{\"object\": \"$kind/$NAME\"}"
  wait "$TP" || true
}

restart_faulted() {   # recorded only; the next capture's fresh start restarts every deployment
  local t0; t0=$(date +%s.%N)
  k -n ob rollout restart "deploy/$TARGET" >/dev/null
  if k -n ob rollout status "deploy/$TARGET" --timeout=300s >/dev/null; then
    stress_note faulted_deployment_restarted "{\"deployment\": \"$TARGET\", \"issued\": $t0, \"rolled_out\": $(date +%s.%N)}"
  else
    stress_note faulted_deployment_restart_incomplete "{\"deployment\": \"$TARGET\", \"issued\": $t0}"
    echo "rollout of $TARGET did not finish in 300 s (recorded)" >&2
  fi
}

finish() {   # stress.json = plan + window + actions; then the fault-process check (always last)
  python3 - "$RAW" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1])
acts = [json.loads(x) for x in open(raw / "stress-actions.jsonl")] if (raw / "stress-actions.jsonl").exists() else []
d = {"plan": json.loads((raw / "stress-plan.json").read_text()),
     "window": json.loads((raw / "window.json").read_text()), "actions": acts}
(raw / "stress.json").write_text(json.dumps(d, indent=1))
PY
  # descriptive here, over the nominal window; export_case.sh judges the actual one and refuses
  "$PY" -m provrca_bench.trackb.incident_checks target --status "$RAW/target-status.jsonl" \
    --fault "$INJECT" "$((INJECT + FAULT_S))" > "$RAW/target-restart-nominal.json" \
    || echo "target container restarted or OOMKilled during the fault (or not polled): export will refuse it as invalid" >&2
  local t left=0
  for t in stresschaos networkchaos; do
    if [ -n "$(k -n ob get "$t" -o name 2>/dev/null)" ]; then echo "leftover $t in ob" >&2; k -n ob get "$t" >&2; left=1; fi
  done
  # decision 3 / build review 6: a declared fault needs a passing fault-process check
  if ! faults_all_ran; then
    echo "incident capture $RAW: the fault process did not run; do not export it" >&2; exit 1
  fi
  [ "$left" = 0 ] || { echo "incident capture $RAW: chaos objects left in ob" >&2; exit 1; }
}

stress_teardown() { restart_faulted; finish; }

# a capture killed mid-fault must not leave the chaos object behind (its duration also ends it)
_incident_exit() {
  _prom_stop
  [ "$INJECTOR" = 0 ] && [ -f "${RAW:-/nonexistent}/chaos.yaml" ] \
    && k delete -f "$RAW/chaos.yaml" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap _incident_exit EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

run_capture
