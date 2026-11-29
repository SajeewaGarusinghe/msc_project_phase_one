# One 12 + 12 min capture (increment 3, generalised in increment 5). Source after lib.sh, then
# call run_capture. Optional hooks, defined by the caller as shell functions:
#   stress_setup     before the collector restart and the window (e.g. a patched loadgen); it may
#                    set PLANNED_START (unix s) to fix the window start in advance
#   stress_inject    run in the background at INJECT (may sleep and act several times)
#   stress_teardown  after the log export (restores the normal deployment)
# A hook records what it did with `stress_note ACTION [json-details]` (stress-actions.jsonl).
# FOLLOW_LOGS=1 (the default since 29 Nov; 0 turns it off) follows every container's log live (`kubectl logs -f`), including pods created
# during the capture, so streams of pods deleted during the window survive.
# Writes RAW=$OUT/capture-<ts>/ with window.json; prints its path.

stress_note() {   # ACTION [DETAILS_JSON]
  python3 -c 'import json,sys,time; print(json.dumps({"t": time.time(), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": sys.argv[1], "details": json.loads(sys.argv[2]) if len(sys.argv) > 2 else None}))' \
    "$@" >> "$RAW/stress-actions.jsonl"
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
      ( k -n ob logs -f "$pod" -c "$ctr" --timestamps --since-time="$since" >> "$f" 2>/dev/null 8>&- & echo $! >> "$RAW/.follow-pids" )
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
  for d in $(k -n ob get deploy -o name); do k -n ob rollout status "$d" --timeout=300s >/dev/null; done
  # Node services leak memory under the OTel SDK (currencyservice and paymentservice were
  # OOMKilled at their 128Mi limit; ~0.4-0.5 MiB/min at 12.8 req/s): restart any above
  # MEM_GUARD_MIB before the window, so no OOM restart falls inside a capture (NOTES.md, inc. 5)
  : > "$RAW/pre-window-restarts.txt"
  for d in currencyservice paymentservice; do
    mib=$(k -n ob top pod -l app=$d --containers 2>/dev/null | awk '$2=="server"{sub("Mi","",$4); print $4}' | head -1)
    if [ -n "$mib" ] && [ "$mib" -gt "${MEM_GUARD_MIB:-64}" ]; then
      log "pre-window restart of $d (server working set ${mib}Mi > ${MEM_GUARD_MIB:-64}Mi)"
      k -n ob rollout restart deploy/$d >/dev/null
      k -n ob rollout status deploy/$d --timeout=300s >/dev/null
      echo "$d ${mib}Mi $(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$RAW/pre-window-restarts.txt"
    fi
  done
  if declare -F stress_setup >/dev/null; then log "stress setup"; stress_setup; fi
  log "restarting the collector for a clean file"
  k -n observability rollout restart deploy/otel-collector >/dev/null
  k -n observability rollout status deploy/otel-collector --timeout=300s >/dev/null
  sleep 5
  # a setup hook may fix the window in advance (PLANNED_START, unix s), e.g. when a pod needs the
  # inject epoch in its environment before the window opens
  if [ -n "${PLANNED_START:-}" ]; then
    [ "$PLANNED_START" -ge "$(date +%s)" ] || { echo "PLANNED_START already passed" >&2; exit 1; }
    sleep $((PLANNED_START - $(date +%s))); START=$PLANNED_START
  else
    START=$(date +%s)
  fi
  END=$((START + PRE + POST)); INJECT=$((START + PRE))
  python3 - "$RAW" "$START" "$END" "$INJECT" "$PRE" "$POST" "${STRESS_KIND:-}" "${WINDOW_NOTE:-clean baseline: no fault injected; inject_time is the capture midpoint}" > "$RAW/window.json" <<'PY'
import json, sys
raw, start, end, inject, pre, post, stress, note = sys.argv[1:9]
print(json.dumps({"pre_window_restarts": open(f"{raw}/pre-window-restarts.txt").read().split("\n")[:-1],
                  "start": int(start), "end": int(end), "nominal_inject_time": int(inject),
                  "pre_s": int(pre), "post_s": int(post), "fault": None, "stress": stress or None, "note": note}))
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
    ( sleep $((INJECT - $(date +%s))); stress_inject ) & INJ=$!
  fi
  log "capturing $((PRE + POST)) s (until $(date -u -d @$END +%H:%M:%SZ))"
  sleep $((END - $(date +%s) + 10))
  [ -n "$INJ" ] && wait "$INJ"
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
  while IFS=$'\t' read -r pod ctr; do
    k -n ob logs "$pod" -c "$ctr" --timestamps --since-time="$SINCE" > "$RAW/logs/${pod}__${ctr}.log"
  done < "$RAW/containers.tsv"
  # pods.json: every pod seen during the window (a deleted pod's owner is still needed by kubelogs)
  if [ -n "$FOLLOW" ]; then
    touch "$RAW/.stop-follow"; wait "$FOLLOW" 2>/dev/null || true
    xargs -r kill < "$RAW/.follow-pids" 2>/dev/null || true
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
  echo "$RAW"
}
