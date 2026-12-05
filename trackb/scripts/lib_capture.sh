# One 12 + 12 min capture (increment 3, generalised in increment 5). Source after lib.sh, then
# call run_capture. Optional hooks, defined by the caller as shell functions:
#   stress_setup     before the collector restart and the window (e.g. a patched loadgen); it may
#                    set PLANNED_START (unix s) to fix the window start in advance
#   stress_inject    run in the background at INJECT - INJECT_LEAD (default 0; the scripted
#                    injector needs a lead for its preflight and then execs at INJECT itself)
#   stress_teardown  after the log export (restores the normal deployment)
# A hook records what it did with `stress_note ACTION [json-details]` (stress-actions.jsonl).
# FOLLOW_LOGS=1 (the default since 29 Nov; 0 turns it off) follows every container's log live (`kubectl logs -f`), including pods created
# during the capture, so streams of pods deleted during the window survive.
# Writes RAW=$OUT/capture-<ts>/ with window.json; prints its path.
# Decisions log "Incident validity rules" (29 Nov): decision 1, every capture starts fresh
# (fresh_start: all 11 OB deployments restarted, FRESH_LOAD_S >= 300 s under load, the collector
# restart last, then the START gate, recorded in window.json; no conditional memory-guard
# restart); decision 2, a collector-lag poller runs from before START to the end
# (collector-lag.jsonl) for export_case.sh's validity rule. A declared fault: FAULT_TYPE,
# FAULT_TARGET, FAULT_DURATION (window.json "fault"); a re-run: RERUN_OF (the invalid capture's
# RAW) and RERUN_INDEX.

stress_note() {   # ACTION [DETAILS_JSON]
  python3 -c 'import json,sys,time; print(json.dumps({"t": time.time(), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": sys.argv[1], "details": json.loads(sys.argv[2]) if len(sys.argv) > 2 else None}))' \
    "$@" >> "$RAW/stress-actions.jsonl"
}

# ---- decision 3 / decision 2 (decisions log 2026-11-29, "Disk and socket faults") -------------
# chaos_process_check KIND NAME: poll the chaos object until trackb.fault_check passes (the fault
# process ran: StressChaos startTime after 1970 and a uid; NetworkChaos AllInjected) or 40 s pass;
# keeps $RAW/chaos-status-NAME.json and $RAW/fault-check-NAME.json and notes the result.
chaos_process_check() {   # KIND NAME [ISSUED_EPOCH]
  local kind=$1 name=$2 issued=${3:-} r=fail
  for _ in $(seq 20); do
    sleep 2
    k -n ob get "$kind" "$name" -o json > "$RAW/chaos-status-$name.json" 2>/dev/null || continue
    if "$PY" -m provrca_bench.trackb.fault_check "$RAW/chaos-status-$name.json" ${issued:+--issued "$issued"} > "$RAW/fault-check-$name.json"; then r=pass; break; fi
  done
  stress_note fault_process_check "{\"object\": \"$kind/$name\", \"result\": \"$r\"}"
  [ "$r" = pass ]
}
# fault_inject_stressng FAULT TARGET DURATION_S: the scripted injector (disk, socket) inside a
# capture's stress_inject hook (set INJECT_LEAD=60: the preflight runs first, the exec happens at
# INJECT, decision 3); blocks for the fault. It reuses the capture's lock (cluster_lock nested).
# Further args go to the injector (e.g. --workers N, the dose ladder; capture_incident.sh).
# $RAW/injector-FAULT/injector.json is the action log; export_case.sh takes inject_time from it.
fault_inject_stressng() {
  local d="$RAW/injector-$1"
  stress_note injector_exec "$(python3 -c 'import json,sys; print(json.dumps({"fault": sys.argv[1], "target": sys.argv[2], "duration_s": int(sys.argv[3]), "extra_args": sys.argv[4:]}))' "$@")"
  PROM_URL=${PROM_URL:-} "$TRACKB/scripts/inject_stressng.sh" "$1" "$2" "$3" "$d" --start-at "$INJECT" --pre-start "$START" "${@:4}" || true
  "$PY" -m provrca_bench.trackb.fault_check "$d/injector.json" > "$RAW/fault-check-injector-$1.json" || true
  stress_note injector_done "$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(json.dumps({"valid": d["valid"], "inject_time": d["epochs"].get("inject_time"), "invalid_reasons": d["invalid_reasons"], "cleanup_verified": (d.get("cleanup") or {}).get("verified")}))' "$d/injector.json" 2>/dev/null || echo '{"valid": false, "error": "no injector.json"}')"
}
# has_fault_artefacts [RAW]: a chaos manifest, chaos status, injector log or declared fault exists
has_fault_artefacts() {
  local r=${1:-$RAW}
  compgen -G "$r/applied-hog*.yaml" >/dev/null || compgen -G "$r/chaos-status-*.json" >/dev/null \
    || compgen -G "$r/injector-*" >/dev/null || compgen -G "$r/fault-check-*.json" >/dev/null \
    || { [ -f "$r/window.json" ] && python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("fault") else 1)' "$r/window.json"; }
}
# faults_all_ran: fail (1) if any fault check of this capture failed or none was made
faults_all_ran() {   # [RAW]
  local f bad=0 n=0 r=${1:-$RAW}
  for f in "$r"/fault-check-*.json; do
    [ -e "$f" ] || continue; n=$((n + 1))
    grep -q '"result": "pass"' "$f" || { echo "fault process check failed: $f" >&2; bad=1; }
  done
  [ "$n" -gt 0 ] || { echo "no fault process check in $r" >&2; bad=1; }
  return $bad
}

# fresh_start (decision 1): restart every OB deployment but the load generator (11), wait for the
# rollouts, then FRESH_LOAD_S (>= 300) s under load. Writes $RAW/fresh-start.json.
fresh_start() {
  local load=${FRESH_LOAD_S:-300} t0 deps
  [ "$load" -ge 300 ] || { echo "FRESH_LOAD_S=$load < 300 (decision 1)" >&2; exit 1; }
  deps=$(k -n ob get deploy -o name | grep -v '/loadgenerator$')
  [ "$(echo "$deps" | wc -l)" = 11 ] || { echo "expected 11 OB deployments besides loadgenerator: $deps" >&2; exit 1; }
  log "fresh start: rollout restart of the 11 OB deployments, then ${load}s under load"
  t0=$(date +%s)
  for d in $deps; do k -n ob rollout restart "$d" >/dev/null; done
  for d in $deps; do k -n ob rollout status "$d" --timeout=600s >/dev/null; done
  local ready; ready=$(date +%s)
  sleep "$load"
  python3 -c 'import json,sys; print(json.dumps({"deployments": sys.argv[1].split(), "restarted_at": int(sys.argv[2]), "rolled_out_at": int(sys.argv[3]), "load_s": int(sys.argv[4])}))' \
    "$(echo $deps | sed 's|deployment.apps/||g')" "$t0" "$ready" "$load" > "$RAW/fresh-start.json"
}
_prom_forward() {   # PROM_URL for the gate (and later checks) while the capture runs
  local port=$((19100 + RANDOM % 800))
  k -n monitoring port-forward svc/prometheus-server "$port:80" > /dev/null 2>&1 8>&- &
  PROM_PF=$!; PROM_URL="http://127.0.0.1:$port"
  for _ in $(seq 30); do curl -sf "$PROM_URL/-/ready" >/dev/null && return 0; sleep 1; done
  echo "prometheus port-forward not ready" >&2; exit 1
}
# _prom_stop: end the port-forward. EVERY command here must succeed, and the function must be safe
# to call twice. It is called once on the success path (run_capture) and again from
# capture_incident.sh's EXIT trap, and `pkill -P` returns 1 when the pid has no children -- which is
# exactly the state the second call finds. Under `set -e`, inside a trap, that 1 ended the shell at
# the trap's first command: the capture exited 1 after writing a complete, healthy capture, and the
# trap never reached `touch .abort`, so nothing recorded why. That is what rejected the first cpu
# dose probe on 2026-12-04 (09-results/p5/2026-12-04-cpu-probe-failure/). Reproduced verbatim, twice.
_prom_stop() {
  if [ -n "${PROM_PF:-}" ]; then
    pkill -P "$PROM_PF" 2>/dev/null || true
    kill "$PROM_PF" 2>/dev/null || true
    PROM_PF=""
  fi
  return 0
}
# _lag_poll (decision 2): every 15 s, now - the newest span end in the collector file's last line
_lag_poll() {
  while [ ! -f "$RAW/.stop-lag" ]; do
    k -n observability exec "$(collector_pod)" -c filereader -- sh -c 'tail -n 1 /data/otlp-traces.jsonl' 2>/dev/null 8>&- \
      | "$PY" -c 'import json,sys,time
from provrca_bench.trackb.inject_stressng import newest_span_end
e = newest_span_end(sys.stdin.read()); t = time.time()
print(json.dumps({"t": t, "lag_s": round(t - e, 2) if e else None}))' >> "$RAW/collector-lag.jsonl" 2>/dev/null || true
    sleep 15
  done
}

_follow_all() {   # start one follower per (pod, container) not yet followed; repeat until stopped
  local since=$1
  while [ ! -f "$RAW/.stop-follow" ]; do
    k -n ob get pods -o json 2>/dev/null | python3 -c '
import json,sys
for p in json.load(sys.stdin)["items"]:
    if p["status"].get("phase") not in ("Running", "Pending"): continue
    cs = [c["name"] for c in p["spec"]["containers"]] + [c["name"] for c in p["spec"].get("initContainers", []) if c.get("restartPolicy") == "Always"]
    for c in cs: print(p["metadata"]["name"], c)' | while read -r pod ctr; do
      f="$RAW/logs-follow/${pod}__${ctr}.log"
      [ -e "$f" ] && continue
      : > "$f"
      # `kubectl` directly, never the `k` function: backgrounding a function makes $! the subshell
      # that runs it, so the recorded pid was the wrapper and the kill below left every
      # `kubectl logs -f` running (measured 4 Dec: 23 orphans still streaming 33 min after a capture,
      # 1.4 GB, one kubelet inotify instance each -- the resource need_inotify exists for).
      kubectl --context "$CTX" -n ob logs -f "$pod" -c "$ctr" --timestamps \
        --since-time="$since" >> "$f" 2>/dev/null 8>&- &
      echo $! >> "$RAW/.follow-pids"
    done
    k -n ob get pods -o json > "$RAW/.pods-now.json" 2>/dev/null && python3 - "$RAW" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1]); seen = raw / "pods-seen.json"
d = json.loads(seen.read_text()) if seen.exists() else {"items": []}
names = {p["metadata"]["name"] for p in d["items"]}
for p in json.loads((raw / ".pods-now.json").read_text())["items"]:
    if p["metadata"]["name"] not in names: d["items"].append(p)
seen.write_text(json.dumps(d))
PY
    sleep 3
  done
}

# _follow_stop SINCE: end every follower of this capture and record whether any survived. The
# streams must be dead before anything reads or copies their files, and a survivor degrades every
# later capture, so the outcome is recorded rather than assumed.
_follow_stop() {
  local since=$1 p recorded=0 left
  if [ -s "$RAW/.follow-pids" ]; then
    while read -r p; do
      [ -n "$p" ] || continue; recorded=$((recorded + 1)); kill -TERM "$p" 2>/dev/null || true
    done < "$RAW/.follow-pids"
    sleep 2
    while read -r p; do
      [ -n "$p" ] || continue; kill -0 "$p" 2>/dev/null && kill -KILL "$p" 2>/dev/null || true
    done < "$RAW/.follow-pids"
    sleep 1
  fi
  # scoped to THIS capture by its --since-time, so a concurrent capture's streams are not counted
  # pgrep -c prints the count and exits 1 when nothing matches, so both are handled
  left=$(pgrep -fc -- "logs -f .*--since-time=$since" 2>/dev/null | tr -cd '0-9' || true); left=${left:-0}
  python3 -c "import json; print(json.dumps({'recorded': $recorded, 'streams_left': $left}))" \
    > "$RAW/followers-stopped.json"
  [ "$left" = 0 ] || echo "WARNING: $left log followers of this capture are still running" >&2
  return 0
}

run_capture() {
  cluster_lock
  need_inotify
  PRE=${PRE:-720}; POST=${POST:-720}
  RAW=${RAW:-$OUT/capture-$(date -u +%Y%m%dT%H%M%SZ)}; mkdir -p "$RAW/logs"
  log "removing attacker-pod / probes so the capture is clean"
  remove_attacker
  k -n ob delete deploy strip-check --ignore-not-found --wait=true >/dev/null
  k -n ob delete pod -l app=trackb-probe --ignore-not-found --wait=true >/dev/null
  [ -z "$(k -n ob get pods -o name | grep -E 'attacker|strip-check|probe' || true)" ] \
    || { echo "non-OB pods still in ob" >&2; exit 1; }
  [ -z "$(k get podchaos,stresschaos,networkchaos -A -o name 2>/dev/null || true)" ] \
    || { echo "chaos experiments still present" >&2; exit 1; }
  need_no_stressng
  fresh_start
  if declare -F stress_setup >/dev/null; then log "stress setup"; stress_setup; fi
  log "restarting the collector for a clean file"
  k -n observability rollout restart deploy/otel-collector >/dev/null
  k -n observability rollout status deploy/otel-collector --timeout=300s >/dev/null
  sleep 5
  _prom_forward
  _lag_poll & local LAGP=$!
  # a setup hook may fix the window in advance (PLANNED_START, unix s), e.g. when a pod needs the
  # inject epoch in its environment before the window opens
  if [ -n "${PLANNED_START:-}" ]; then
    [ "$PLANNED_START" -ge "$(date +%s)" ] || { echo "PLANNED_START already passed" >&2; exit 1; }
    sleep $((PLANNED_START - $(date +%s))); START=$PLANNED_START
  else
    START=$(date +%s)
  fi
  END=$((START + PRE + POST)); INJECT=$((START + PRE))
  # START gate (decision 1): every server container at restartCount 0, <= 30 socket fds in
  # currencyservice and paymentservice, memory usage < 60 % of the limit
  k -n ob get pods -o json > "$RAW/pods-gate.json"
  if ! "$PY" -m provrca_bench.trackb.incident_checks gate --prom-url "$PROM_URL" --pods "$RAW/pods-gate.json" \
       --time "$START" > "$RAW/start-gate.json"; then
    touch "$RAW/.stop-lag"; kill "$LAGP" 2>/dev/null || true; _prom_stop
    echo "START gate failed (decision 1): $(cat "$RAW/start-gate.json")" >&2; exit 1
  fi
  python3 - "$RAW" "$START" "$END" "$INJECT" "$PRE" "$POST" "${STRESS_KIND:-}" "${WINDOW_NOTE:-clean baseline: no fault injected; inject_time is the capture midpoint}" > "$RAW/window.json" <<'PY'
import json, os, sys
raw, start, end, inject, pre, post, stress, note = sys.argv[1:9]
fault = None
if os.environ.get("FAULT_TYPE"):
    fault = {"type": os.environ["FAULT_TYPE"], "target": os.environ.get("FAULT_TARGET"),
             "duration_s": int(os.environ["FAULT_DURATION"]) if os.environ.get("FAULT_DURATION") else None}
print(json.dumps({"fresh_start": json.load(open(f"{raw}/fresh-start.json")),
                  "start_gate": json.load(open(f"{raw}/start-gate.json")),
                  "start": int(start), "end": int(end), "nominal_inject_time": int(inject),
                  "pre_s": int(pre), "post_s": int(post), "fault": fault, "stress": stress or None, "note": note,
                  "rerun_of": os.environ.get("RERUN_OF") or None, "rerun_index": int(os.environ.get("RERUN_INDEX", "0"))}))
PY
  k -n ob get pods -o json > "$RAW/pods-start.json"
  cp "$RAW/pods-start.json" "$RAW/pods-seen.json"
  local FOLLOW=""
  if [ "${FOLLOW_LOGS:-1}" = 1 ]; then
    mkdir -p "$RAW/logs-follow"
    _follow_all "$(date -u -d @"$START" +%Y-%m-%dT%H:%M:%SZ)" & FOLLOW=$!
  fi
  local INJ=""
  if declare -F stress_inject >/dev/null; then
    ( s=$((INJECT - ${INJECT_LEAD:-0} - $(date +%s))); [ "$s" -gt 0 ] && sleep "$s"; stress_inject ) & INJ=$!
    echo "$INJ" > "$RAW/.hook-pid"     # the caller's exit trap may stop the hook tree (inc7 review R1)
  fi
  log "capturing $((PRE + POST)) s (until $(date -u -d @$END +%H:%M:%SZ))"
  sleep $((END - $(date +%s) + 10))
  [ -n "$INJ" ] && wait "$INJ"
  touch "$RAW/.stop-lag"; wait "$LAGP" 2>/dev/null || true
  log "exporting the collector file and the log streams"
  collector_copy "$RAW/otlp-traces.jsonl"
  SINCE=$(date -u -d @"$START" +%Y-%m-%dT%H:%M:%SZ)
  k -n ob get pods -o json > "$RAW/pods-end.json"
  python3 - "$RAW/pods-end.json" > "$RAW/containers.tsv" <<'PY'
import json, sys
for p in json.load(open(sys.argv[1]))["items"]:
    for c in p["spec"]["containers"]:
        print(p["metadata"]["name"], c["name"], sep="\t")
    for c in p["spec"].get("initContainers", []):
        if c.get("restartPolicy") == "Always":   # native sidecars (istio-proxy)
            print(p["metadata"]["name"], c["name"], sep="\t")
PY
  # the followers are stopped FIRST, so that every stream is frozen before it is read or copied:
  # the post-hoc read below and the reconciliation after it both compare and copy these files, and a
  # file still being appended to is counted at one length and copied at another (measured 4 Dec:
  # log-sources.tsv recorded 211,749 lines for a stream whose exported copy has 211,821).
  if [ -n "$FOLLOW" ]; then
    touch "$RAW/.stop-follow"; wait "$FOLLOW" 2>/dev/null || true
    _follow_stop "$SINCE"
  fi
  while IFS=$'\t' read -r pod ctr; do
    k -n ob logs "$pod" -c "$ctr" --timestamps --since-time="$SINCE" > "$RAW/logs/${pod}__${ctr}.log"
  done < "$RAW/containers.tsv"
  # pods.json: every pod seen during the window (a deleted pod's owner is still needed by kubelogs)
  if [ -n "$FOLLOW" ]; then
    # a stream of a pod that no longer exists is taken from its follower
    # and a live stream replaces the post-hoc read when it holds more lines: kubelet rotation
    # (container-log-max-size) can drop the start of a busy sidecar's log before the post-hoc
    # read (G2-T1b agent, 29 Nov: frontend sidecar began 836 s late). Both copies are kept.
    mkdir -p "$RAW/logs-posthoc"
    printf 'stream\tsource\tposthoc_lines\tfollow_lines\n' > "$RAW/log-sources.tsv"
    for f in "$RAW"/logs-follow/*.log; do
      b=$(basename "$f"); nf=$(wc -l < "$f")
      if [ ! -e "$RAW/logs/$b" ]; then
        cp "$f" "$RAW/logs/$b"; printf '%s\tfollow(pod gone)\t-\t%s\n' "$b" "$nf" >> "$RAW/log-sources.tsv"
      else
        np=$(wc -l < "$RAW/logs/$b")
        if [ "$nf" -gt "$np" ]; then
          cp "$RAW/logs/$b" "$RAW/logs-posthoc/$b"; cp "$f" "$RAW/logs/$b"; src=follow
        else src=posthoc; fi
        printf '%s\t%s\t%s\t%s\n' "$b" "$src" "$np" "$nf" >> "$RAW/log-sources.tsv"
      fi
    done
    python3 - "$RAW" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1])
seen = json.loads((raw / "pods-seen.json").read_text())
end = json.loads((raw / "pods-end.json").read_text())
names = {p["metadata"]["name"] for p in end["items"]}
end["items"] += [p for p in seen["items"] if p["metadata"]["name"] not in names]
(raw / "pods.json").write_text(json.dumps(end))
PY
  else
    cp "$RAW/pods-end.json" "$RAW/pods.json"
  fi
  k -n ob get pods -o wide > "$RAW/pods.txt"
  python3 -c "import json; d=json.load(open('$RAW/pods-end.json')); print(json.dumps({p['metadata']['name']: sum(c.get('restartCount',0) for c in p['status'].get('containerStatuses',[])) for p in d['items']}))" > "$RAW/restarts.json"
  ( cd "$RAW" && sha256sum otlp-traces.jsonl logs/*.log > SHA256SUMS )
  if declare -F stress_teardown >/dev/null; then log "stress teardown"; stress_teardown; fi
  _prom_stop
  echo "$RAW"
}
