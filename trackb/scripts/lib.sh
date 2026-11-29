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
