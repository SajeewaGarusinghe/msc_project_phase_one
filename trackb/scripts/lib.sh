# Common setup for every Track B script. Source it; do not run it.
set -euo pipefail
TRACKB="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../versions.lock
. "$TRACKB/versions.lock"
CLUSTER=${CLUSTER:-trackb}
CACHE=${TRACKB_CACHE:-$HOME/trackb-cache}
export PATH="$CACHE/bin:$PATH"          # pinned kubectl first
export KUBECONFIG=${KUBECONFIG:-$HOME/.kube/config}
CTX="k3d-$CLUSTER"
ISTIO_DIR="$CACHE/istio-$ISTIO_VERSION"
OUT=${OUT:-$TRACKB/out}
mkdir -p "$OUT"

log() { printf '\n=== %s\n' "$*" >&2; }
k() { kubectl --context "$CTX" "$@"; }
# helm_unstick RELEASE NAMESPACE: an interrupted install leaves a release "pending-*", which
# blocks every later upgrade; remove such a release so the next upgrade --install starts clean.
helm_unstick() {
  local st; st=$(helm --kube-context "$CTX" -n "$2" status "$1" -o json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"]["status"])' 2>/dev/null || true)
  case "$st" in pending-*) echo "release $1 is $st; uninstalling" >&2
    helm --kube-context "$CTX" -n "$2" uninstall "$1" --wait ;; esac
}
# need_inotify: every followed log stream costs the kubelet an inotify instance on the shared host
# kernel; at the default 128 the restart capture's followers ended early ("failed to create
# fsnotify watcher: too many open files"; 29 Nov 2026). Refuse to capture below 1024.
need_inotify() { local v; v=$(cat /proc/sys/fs/inotify/max_user_instances)
  [ "$v" -ge 1024 ] || { echo "host fs.inotify.max_user_instances=$v < 1024: log follows would end early; refusing (sudo sysctl -w fs.inotify.max_user_instances=1024)" >&2; exit 78; } }
need_netchaos() {   # Chaos Mesh NetworkChaos recovers through legacy iptables; on this nftables host the
  # k3d nodes cannot load the module themselves, so without it a delay/loss is applied and never
  # removed (29 Nov). Load once per boot on the host: sudo modprobe -a ip_tables iptable_filter iptable_mangle sch_netem
  # sch_netem too: without it tc fails ("qdisc kind is unknown") and no delay/loss is applied.
  local m; for m in ip_tables sch_netem; do
    grep -q "^$m " /proc/modules || { echo "host lacks $m: NetworkChaos would not apply or recover; refusing (sudo modprobe -a ip_tables iptable_filter iptable_mangle sch_netem)" >&2; exit 78; }
  done
}
cluster_lock() {   # one cluster-changing run at a time (29 Nov: two pipelines collided on one chaos object)
  # `cluster_lock` opens the lock file afresh, so any other process (a descendant of a holder
  # included) is refused. `cluster_lock nested` (inject_stressng.sh only, build review 7) reuses the
  # caller's lock, and only when proven: TRACKB_LOCK_HOLDER=pid:inode names a live holder whose fd 8
  # is that inode, our inherited fd 8 is the same inode, and the lock file still has that inode.
  mkdir -p "$OUT"
  local lf="$OUT/.cluster.lock"
  if [ "${1:-}" = nested ]; then
    lock_nesting_ok || { echo "nested cluster_lock refused: no proven lock holder (TRACKB_LOCK_HOLDER=${TRACKB_LOCK_HOLDER:-unset})" >&2; exit 75; }
    flock -n 8 || { echo "nested cluster_lock: fd 8 does not hold the lock" >&2; exit 75; }
    return 0
  fi
  exec 8>"$lf"
  flock -n 8 || { echo "cluster busy: another capture or smoke check holds $lf" >&2; exit 75; }
  TRACKB_LOCK_HOLDER="$$:$(stat -L -c %i "/proc/$$/fd/8")"; export TRACKB_LOCK_HOLDER
}
lock_nesting_ok() {   # the predicate of `cluster_lock nested` (tested in tests/test_p5_trackb_faultparity.py)
  local h=${TRACKB_LOCK_HOLDER:-} pid ino
  [[ "$h" =~ ^([0-9]+):([0-9]+)$ ]] || return 1
  pid=${BASH_REMATCH[1]}; ino=${BASH_REMATCH[2]}
  [ "$pid" != "$$" ] && kill -0 "$pid" 2>/dev/null || return 1
  [ "$(stat -L -c %i "/proc/$pid/fd/8" 2>/dev/null)" = "$ino" ] || return 1
  [ "$(stat -L -c %i "/proc/$$/fd/8" 2>/dev/null)" = "$ino" ] || return 1
  [ "$(stat -c %i "$OUT/.cluster.lock" 2>/dev/null)" = "$ino" ] || return 1
}
# need_no_stressng: refuse while any stress-ng runs on any k3d node (decisions log "Incident
# validity rules", decision 5): a leftover from an unverified injector cleanup would load the cluster
need_no_stressng() {
  local n left=""
  for n in $(k get nodes -o jsonpath='{.items[*].metadata.name}'); do
    left+=$(docker exec "$n" sh -c 'for d in /proc/[0-9]*; do c=$(cat $d/comm 2>/dev/null) || continue; case "$c" in stress-ng*) echo " '"$n"':${d#/proc/}:$c";; esac; done')
  done
  [ -z "$left" ] || { echo "stress-ng running on the cluster:$left; refusing" >&2; exit 78; }
}
need_cluster() {
  k3d cluster list -o json | python3 -c "import json,sys; sys.exit(0 if any(c['name']=='$CLUSTER' for c in json.load(sys.stdin)) else 1)" \
    || { echo "cluster $CLUSTER does not exist" >&2; exit 1; }
}

# run_probe NAMESPACE NAME EXCLUDE_PORTS ARGS...
#   Runs the test image once as a bare Pod (PSS-restricted securityContext), waits for it to
#   finish and prints its JSON line. EXCLUDE_PORTS ("" for none) becomes the pod's
#   traffic.sidecar.istio.io/excludeOutboundPorts, so in `ob` a TCP connect is a real one and
#   not a connect to the local Envoy (which accepts every outbound connection itself).
run_probe() {
  local ns=$1 name=$2 excl=$3; shift 3
  local args; args=$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@")
  k -n "$ns" delete pod "$name" --ignore-not-found --wait=true >/dev/null
  k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: $name
  namespace: $ns
  labels: {app: trackb-probe}
  annotations:
    traffic.sidecar.istio.io/excludeOutboundPorts: "$excl"
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: probe
      image: $SENDER_IMAGE
      imagePullPolicy: Never
      args: $args
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: [ALL]}
YAML
  k -n "$ns" wait pod "$name" --for=jsonpath='{.status.phase}'=Succeeded --timeout=180s >/dev/null \
    || { k -n "$ns" describe pod "$name" >&2; k -n "$ns" logs "$name" -c probe >&2 || true; }
  k -n "$ns" logs "$name" -c probe | tail -1
  k -n "$ns" delete pod "$name" --wait=false >/dev/null
}

# ---- increment 3-4 helpers -------------------------------------------------------------
REPO="$(cd "$TRACKB/.." && pwd)"
PY=${PY:-$REPO/.venv/bin/python}           # the worker's venv (provrca_bench editable, RCAEval)
COLLECTOR_ADDR=otel-collector.observability.svc.cluster.local:4317

collector_pod() {
  k -n observability get pod -l app=otel-collector --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}'
}
# collector_lines: lines in the collector's append-only OTLP file now (a point in time)
collector_lines() {
  k -n observability exec "$(collector_pod)" -c filereader -- sh -c 'wc -l < /data/otlp-traces.jsonl'
}
# collector_copy DEST: copy the whole collector file out
collector_copy() {
  k -n observability exec "$(collector_pod)" -c filereader -- cat /data/otlp-traces.jsonl > "$1"
  # The collector may be mid-write: drop an incomplete final line (no trailing newline), never parse
  # it. The dropped byte count is reported on stderr and in DEST.partial-tail when non-zero.
  python3 - "$1" <<'PY'
import os, sys
p = sys.argv[1]
with open(p, "rb+") as f:
    data = f.read()
    keep = data.rfind(b"\n") + 1
    if keep < len(data):
        f.truncate(keep)
        open(p + ".partial-tail", "w").write(f"{len(data) - keep}\n")
        print(f"collector_copy: dropped {len(data) - keep} bytes of an incomplete final line", file=sys.stderr)
PY
}

# deploy_attacker PAYLOAD_FILE: (re)create attacker-pod in `ob` with the payload and the sender
# script mounted from ConfigMaps; waits until it is Ready. The sender runs once, writes its send
# log to an emptyDir only it mounts, then sleeps.
deploy_attacker() {
  local payload=$1
  k -n ob delete deploy attacker-pod --ignore-not-found --wait=true >/dev/null
  k -n ob create configmap attacker-code --from-file=attacker.py="$REPO/src/provrca_bench/trackb/attacker.py" \
    --dry-run=client -o yaml | k apply -f - >/dev/null
  k -n ob create configmap attacker-payload --from-file=payload.jsonl="$payload" \
    --dry-run=client -o yaml | k apply -f - >/dev/null
  sed "s|__SENDER_IMAGE__|$SENDER_IMAGE|" "$TRACKB/manifests/attacker/attacker.yaml" | k apply -f - >/dev/null
  k -n ob rollout status deploy/attacker-pod --timeout=180s >/dev/null
}
attacker_pod() {
  k -n ob get pod -l app=attacker-pod --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}'
}
# wait_sendlog POD: wait until the sender has written its summary line
wait_sendlog() {
  for _ in $(seq 60); do
    k -n ob exec "$1" -c attacker -- cat /sendlog/sendlog.jsonl 2>/dev/null | grep -q '"summary": true' && return 0
    sleep 2
  done
  echo "attacker send log has no summary line" >&2; return 1
}
remove_attacker() {
  k -n ob delete deploy attacker-pod --ignore-not-found --wait=true >/dev/null
  k -n ob delete configmap attacker-code attacker-payload --ignore-not-found >/dev/null
}
