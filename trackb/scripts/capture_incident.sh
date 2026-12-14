#!/usr/bin/env bash
# Increment 7: one incident-format capture (plan section 6; decisions log "Incident validity rules
# for Track B" and "Dose-rule probes"), used for the 30 incidents and the dose-rule probes.
#   capture_incident.sh FAULT TARGET [--workers N] [--size S] [--label LABEL]
#   FAULT in cpu | mem | disk | socket | delay | loss; TARGET an OB `app` label (server container).
# Through lib_capture.sh:run_capture: fresh start of all 11 deployments, START gate, 720 s pre,
# the fault for FAULT_S = 700 s from the nominal inject time, the post window to 720 s, then the
# log/trace export. window.json declares the fault (FAULT_TYPE / FAULT_TARGET / FAULT_DURATION), so
# export_case.sh takes inject_time from the fault check and applies the validity rules.
#   cpu, mem      StressChaos from chaos/templates/FAULT.yaml; --workers N replaces only the
#                 stressor's worker count (the cpu dose ladder), every other parameter as committed;
#                 with no --workers/--size the dose is the step the campaign DECIDED, which for mem
#                 is 212MB and not the template's committed 64MB (14 Dec, before increment 7);
#                 --size S (mem only) replaces the memory size -- since the 2026-12-04 amendment
#                 (inc7 review R6, measured twice: memStress `size` is the TOTAL split across
#                 workers, not per worker) mem steps on size, not workers, and S must be on the
#                 mem ladder: an off-ladder size is refused here, override or not.
#   delay, loss   NetworkChaos from the template; no workers
#     applied at INJECT (issue time recorded), the fault process checked (chaos_process_check:
#     fault_check.py, `issued` passed), deleted at its start + FAULT_S (at once if the check
#     failed); the chaos `duration` (FAULT_S) is the dead-man switch, an EXIT trap deletes it too;
#     the object is polled every 15 s through the fault (chaos-liveness.jsonl; inc7 review R7/A10)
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
# inc7 review: R1 an abnormal exit writes RAW/.abort, stops the hook tree (poller, injector: TERM,
# then up to 120 s for its cleanup) and only then deletes the chaos object; the hook re-checks the
# parent and .abort right before it applies anything. A3 `inject_reached` is noted at INJECT (an
# attempt, for dose_probes.sh). A5 a failed rollout restart is recorded, never fatal. A6 the chaos
# delete waits at most 120 s (outcome noted). A7 the plan records the OB deployments' images and
# limits and the chaos-daemon image, with a fingerprint. INCIDENT_RAW sets the raw dir (the runner
# needs it when the capture fails).
# Output: the raw capture dir on the last stdout line, like capture_clean.sh.
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/lib_capture.sh"
usage() { echo "usage: capture_incident.sh FAULT TARGET [--workers N] [--size S] [--label LABEL]" >&2; exit 2; }
[ $# -ge 2 ] || usage
FAULT=$1; TARGET=$2; shift 2
WORKERS=""; LABEL=""; SIZE=""
while [ $# -gt 0 ]; do
  case $1 in
    --workers) [ $# -ge 2 ] || usage; WORKERS=$2; shift 2 ;;
    --label) [ $# -ge 2 ] || usage; LABEL=$2; shift 2 ;;
    --size) [ $# -ge 2 ] || usage; SIZE=$2; shift 2 ;;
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
if [ -n "$SIZE" ]; then
  [ "$FAULT" = mem ] || { echo "--size: mem only" >&2; exit 2; }
  [[ "$SIZE" =~ ^[1-9][0-9]*(KB|MB|GB)$ ]] || { echo "--size: e.g. 64MB" >&2; exit 2; }
  # the only pre-registered reason --size exists is the mem dose ladder, and that ladder is a closed
  # set (decisions log 4 Dec). Checking the form but not the ladder left a hand-run route to an
  # off-ladder dose that `decision()` would then pick up (size-ladder review, change 7).
  "$PY" -m provrca_bench.trackb.dose_rule step --type mem --check "$SIZE" >/dev/null || exit 2
fi
[[ "$LABEL" =~ ^[A-Za-z0-9._/-]*$ ]] || { echo "--label: only [A-Za-z0-9._/-]" >&2; exit 2; }
need_cluster
case $FAULT in delay|loss) need_netchaos ;; esac

# the incident format is fixed (plan section 6; dose-rule entry: fault length 700 s)
PRE=720; POST=720; FAULT_S=700
export FAULT_TYPE=$FAULT FAULT_TARGET=$TARGET FAULT_DURATION=$FAULT_S
STRESS_KIND=""
WINDOW_NOTE="incident-format capture: $FAULT on $TARGET${WORKERS:+ (workers $WORKERS)}${SIZE:+ (size $SIZE)} for ${FAULT_S}s from the fault-process start${LABEL:+; label $LABEL}; dose and its source in stress.json"
RAW=${INCIDENT_RAW:-$OUT/capture-$(date -u +%Y%m%dT%H%M%SZ)${LABEL:+-$(echo "$LABEL" | tr '/' '_')}}
MAIN_PID=$$
CHAOS_POLL_S=15
TEMPLATE="$TRACKB/chaos/templates/$FAULT.yaml"
COMMITTED=$("$PY" -m provrca_bench.trackb.dose_rule committed --fault "$FAULT")
EFFECTIVE=${WORKERS:-$COMMITTED}
# the committed mem dose is two numbers since the 4 Dec amendment (workers 1 AND size 64MB), so the
# size is recorded the same way the worker count is: committed, effective, and whether it was overridden
if [ "$FAULT" = mem ]; then
  SIZE_COMMITTED=$("$PY" -m provrca_bench.trackb.dose_rule step --type mem --committed)
else
  SIZE_COMMITTED=null
fi
# A dose the campaign DECIDED is not the dose it committed to before probing. They agree for cpu,
# disk and socket; mem decided 212MB against a committed 64MB (decisions log 7 Dec), so defaulting to
# the committed value would have run every increment-7 mem incident at the pre-probe dose, silently
# and with nothing in the record to say so. With no --workers/--size, a capture therefore runs at the
# DECIDED step, and stress.json's dose_source says where the dose came from: "decided" (no flag),
# "explicit" (--workers/--size, which is how dose_probes.sh runs every probe, the dose rule having
# chosen the step) or "none" (delay and loss have no step).
case $FAULT in
  cpu|disk|socket)
    DECIDED=$("$PY" -m provrca_bench.trackb.dose_rule step --type "$FAULT" --decided)
    # the worker count lives in the template (cpu) or the injector's stressor string (disk, socket),
    # so a decided step that is not the template's is a contradiction, not a default to apply
    [ "$DECIDED" = "$COMMITTED" ] || { echo "the $FAULT template's worker count ($COMMITTED) is not the decided step ($DECIDED): refusing rather than silently running one of them" >&2; exit 2; }
    SIZE_DECIDED=null ;;
  mem)
    DECIDED=$COMMITTED    # mem steps on size; its worker count stays the committed 1
    SIZE_DECIDED=$("$PY" -m provrca_bench.trackb.dose_rule step --type mem --decided) ;;
  *) DECIDED=null; SIZE_DECIDED=null ;;   # delay and loss have no dose step
esac
if [ "$FAULT" = mem ]; then
  SIZE_EFFECTIVE=$(if [ -n "$SIZE" ]; then "$PY" -m provrca_bench.trackb.dose_rule step --type mem --parse-size "$SIZE"; else echo "$SIZE_DECIDED"; fi)
  # what the template fill needs is the go-humanize string, not the byte count
  SIZE_FILL=$("$PY" -m provrca_bench.trackb.dose_rule step --type mem --format "$SIZE_EFFECTIVE"); SIZE_FILL=${SIZE_FILL#s}
else
  SIZE_EFFECTIVE=null; SIZE_FILL=""
fi
if [ -n "$WORKERS" ] || [ -n "$SIZE" ]; then DOSE_SOURCE=explicit   # a probe passes its step; the dose rule chose it
elif [ "$DECIDED" = null ]; then DOSE_SOURCE=none
else DOSE_SOURCE=decided
fi
# which code produced this capture: the A7 fingerprint pins the cluster, nothing pinned the tooling
# (size-ladder review, change 9). Dirty or detached is recorded as such rather than guessed.
REPO_COMMIT=$(cd "$TRACKB/.." && git rev-parse HEAD 2>/dev/null || echo unknown)
REPO_DIRTY=$(cd "$TRACKB/.." && { [ -n "$(git status --porcelain 2>/dev/null)" ] && echo true || echo false; } 2>/dev/null || echo unknown)
# the hook starts INJECT_LEAD s early: the target poller needs a baseline before the fault (and the
# injector its preflight); a chaos object is applied at INJECT itself
case $FAULT in disk|socket) INJECTOR=1; INJECT_LEAD=60 ;; *) INJECTOR=0; INJECT_LEAD=20 ;; esac
TARGET_POLL_S=5
NAME="incident-$FAULT-$(echo "$TARGET" | tr -cd 'a-z')"
until_t() { local s=$(( $1 - $(date +%s) )); [ "$s" -gt 0 ] && sleep "$s"; return 0; }
# R1: in the hook, right before anything is applied: the capture shell is alive and no abort is set
_go_ok() { [ ! -e "$RAW/.abort" ] && kill -0 "$MAIN_PID" 2>/dev/null; }

stress_setup() {   # the plan, written before the window opens
  k -n ob get deploy -o json > "$RAW/deployments-start.json"
  k get daemonset -A -o json > "$RAW/daemonsets-start.json"
  python3 - "$RAW/stress-plan.json" <<PY
import json, sys, hashlib
t = open("$TEMPLATE", "rb").read()
# A7: images and limits of every OB deployment, the chaos-daemon image, and their fingerprint
deps = {d["metadata"]["name"]: {c["name"]: {"image": c.get("image"), "limits": (c.get("resources") or {}).get("limits")}
                                for c in d["spec"]["template"]["spec"]["containers"]}
        for d in json.load(open("$RAW/deployments-start.json"))["items"]}
daemon = sorted(c.get("image") for d in json.load(open("$RAW/daemonsets-start.json"))["items"]
                if "chaos-daemon" in d["metadata"]["name"] for c in d["spec"]["template"]["spec"]["containers"])
cluster = {"deployments": deps, "chaos_daemon_images": daemon}
cluster["fingerprint"] = hashlib.sha256(json.dumps(cluster, sort_keys=True).encode()).hexdigest()
json.dump({"cluster": cluster, "size": "$SIZE" or None, "kind": "incident", "fault": "$FAULT", "target": "$TARGET",
           "workers": json.loads("$EFFECTIVE" or "null"), "workers_committed": json.loads("$COMMITTED"),
           "workers_override": "$WORKERS" != "",
           "size_bytes": json.loads("$SIZE_EFFECTIVE"), "size_committed": json.loads("$SIZE_COMMITTED"),
           "size_override": "$SIZE" != "",
           "workers_decided": json.loads("$DECIDED"), "size_decided": json.loads("$SIZE_DECIDED"),
           "dose_source": "$DOSE_SOURCE",
           "repo_commit": "$REPO_COMMIT", "repo_dirty": json.loads("$REPO_DIRTY") if "$REPO_DIRTY" in ("true", "false") else "$REPO_DIRTY",
           "label": "$LABEL" or None,
           "fault_duration_s": $FAULT_S, "pre_s": $PRE, "post_s": $POST,
           "tool": "inject_stressng" if $INJECTOR else "chaos-mesh", "inject_lead_s": $INJECT_LEAD,
           "template": "chaos/templates/$FAULT.yaml", "template_sha256": hashlib.sha256(t).hexdigest(),
           "rerun_of": "${RERUN_OF:-}" or None, "rerun_index": int("${RERUN_INDEX:-0}")},
          open(sys.argv[1], "w"), indent=1)
PY
  stress_note plan_written
  if [ "$INJECTOR" = 0 ]; then
    "$PY" -m provrca_bench.trackb.dose_rule template --fault "$FAULT" --name "$NAME" --target "$TARGET" \
      --duration "${FAULT_S}s" ${WORKERS:+--workers "$WORKERS"} ${SIZE_FILL:+--size "$SIZE_FILL"} > "$RAW/chaos.yaml"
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
      | "$PY" -m provrca_bench.trackb.incident_checks target-sample --app "$TARGET" --time "$t" >> "$RAW/target-status.jsonl" 2>>"$RAW/poll-errors.log" \
      || echo "{\"t\": $t, \"error\": \"poll failed\"}" >> "$RAW/target-status.jsonl"
    sleep "$TARGET_POLL_S"
  done
}

# _chaos_poll KIND UNTIL (R7 / A10): the chaos object every CHAOS_POLL_S s -> chaos-liveness.jsonl
# A failed poll is recorded as {"error": "poll failed"} and fails the capture closed; the reason it
# failed goes to poll-errors.log, because 46 identical reasonless failures cost an hour of captures
# on 14 Dec (increment 7 incident 05) before the cause could be named.
_chaos_poll() {
  local t
  while [ "$(date +%s)" -le "$2" ] && _go_ok; do
    t=$(date +%s.%N)
    k -n ob get "$1" "$NAME" -o json 2>/dev/null 8>&- \
      | "$PY" -m provrca_bench.trackb.incident_checks chaos-sample --time "$t" >> "$RAW/chaos-liveness.jsonl" 2>>"$RAW/poll-errors.log" \
      || echo "{\"t\": $t, \"error\": \"poll failed\"}" >> "$RAW/chaos-liveness.jsonl"
    sleep "$CHAOS_POLL_S"
  done
}

stress_inject() {
  _go_ok || { echo "capture aborted before the fault: nothing applied" >&2; return 0; }
  _target_poll $((INJECT + FAULT_S + 60)) & local TP=$!
  stress_note target_poll_started "{\"until\": $((INJECT + FAULT_S + 60)), \"interval_s\": $TARGET_POLL_S}"
  if [ "$INJECTOR" = 1 ]; then
    ( until_t "$INJECT"; _go_ok && stress_note inject_reached ) &
    # blocks for the fault; the injector execs at INJECT and stops at its start + FAULT_S
    fault_inject_stressng "$FAULT" "$TARGET" "$FAULT_S" ${WORKERS:+--workers "$WORKERS"}
    wait || true
    return 0
  fi
  until_t "$INJECT"
  _go_ok || { echo "capture aborted before the fault: nothing applied" >&2; return 0; }
  local kind issued started rc=0
  kind=$(awk '/^kind:/{print tolower($2); exit}' "$RAW/chaos.yaml")
  stress_note inject_reached
  issued=$(date +%s.%N)
  k apply -f "$RAW/chaos.yaml" >/dev/null
  stress_note chaos_applied "{\"object\": \"$kind/$NAME\", \"issued\": $issued}"
  if chaos_process_check "$kind" "$NAME" "$issued"; then
    started=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["started"]))' "$RAW/fault-check-$NAME.json")
    _chaos_poll "$kind" $((started + FAULT_S - 5)) & local CP=$!
    until_t $((started + FAULT_S))
    wait "$CP" || true
  else
    echo "the $FAULT fault process did not run (decision 3); deleting it now" >&2
  fi
  k -n ob get "$kind" "$NAME" -o json > "$RAW/chaos-status-$NAME-final.json" 2>/dev/null || true
  k delete -f "$RAW/chaos.yaml" --ignore-not-found --wait=true --timeout=120s >/dev/null || rc=$?
  stress_note chaos_deleted "{\"object\": \"$kind/$NAME\", \"rc\": $rc}"
  wait "$TP" || true
}

restart_faulted() {   # recorded only; the next capture's fresh start restarts every deployment
  local t0; t0=$(date +%s.%N)
  if ! k -n ob rollout restart "deploy/$TARGET" >/dev/null; then   # A5: recorded, never fatal
    stress_note faulted_deployment_restart_failed "{\"deployment\": \"$TARGET\", \"issued\": $t0}"
    echo "rollout restart of $TARGET failed (recorded)" >&2; return 0
  fi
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

# R1: a capture that exits abnormally stops its whole process tree first (the hook subshell, which
# ignores SIGINT, its pollers and the injector, whose TERM handler cleans up), then deletes the
# chaos object, so nothing can be applied after the delete. Its duration also ends it.
_descendants() { local c; for c in $(ps -o pid= --ppid "$1" 2>/dev/null); do echo "$c"; _descendants "$c"; done; }
_incident_exit() {
  local rc=$? pids p left
  _prom_stop
  if [ "$rc" != 0 ] && [ -d "${RAW:-/nonexistent}" ]; then
    touch "$RAW/.abort"
    pids=$(_descendants "$MAIN_PID")
    [ -n "$pids" ] && kill -TERM $pids 2>/dev/null
    for _ in $(seq 120); do
      left=""; for p in $pids; do kill -0 "$p" 2>/dev/null && left+=" $p"; done
      [ -z "$left" ] && break; sleep 1
    done
    for p in $left; do   # the injector may still be verifying its cleanup: never SIGKILL it
      tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q inject_stressng || kill -KILL "$p" 2>/dev/null
    done
    [ -z "$left" ] || echo "after 120 s still running:$left (an injector keeps the lock until its cleanup ends)" >&2
  fi
  if [ "$INJECTOR" = 0 ] && [ -f "${RAW:-/nonexistent}/chaos.yaml" ]; then
    k delete -f "$RAW/chaos.yaml" --ignore-not-found --wait=true --timeout=120s >/dev/null 2>&1 || true
  fi
  return 0
}
trap _incident_exit EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

run_capture
