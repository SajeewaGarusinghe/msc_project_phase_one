#!/usr/bin/env bash
# Namespace binding (post-build security review, fix 3): a Deployment named after a real service
# (`checkoutservice`) in namespace `outsider` sends one span claiming checkoutservice. The collector
# resolves the connection to that pod (its ClusterRole covers every namespace), so the output must
# carry k8s.deployment.name=checkoutservice and k8s.namespace.name=outsider, and still
# provrca.sender=UNATTRIBUTED: transform/sender only gives a Deployment's name as sender in `ob`.
# Attribution must then reject the span (ATTR_MISMATCH sender_unattributed).
#
# The NetworkPolicy on 4317 normally stops `outsider` before the collector sees anything (G1-T3),
# which would make this test vacuous. So it adds a TEMPORARY NetworkPolicy in `observability`
# admitting 4317 only from pods labelled trackb-nsbind=true in `outsider`, and deletes it (and the
# Deployment) on exit. It takes the cluster lock: it must not overlap a capture.
# Without fix 3 applied (the old transform) this test fails: the sender comes out `checkoutservice`.
# Needs: the cluster up, the collector running config.yaml with fix 3, the test image loaded.
# Prints one JSON object; exit 0 on pass, 1 on fail.
. "$(dirname "$0")/lib.sh"
need_cluster
cluster_lock
NS=outsider; DEP=checkoutservice
NONCE=$(date +%s)-$RANDOM
SPAN="ns-binding-$NONCE"
RUN="$OUT/nsbind-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
cleanup() {
  k -n observability delete networkpolicy trackb-nsbind-allow --ignore-not-found --wait=false >/dev/null || true
  k -n "$NS" delete deploy "$DEP" --ignore-not-found --wait=false >/dev/null || true
}
trap cleanup EXIT
cleanup   # stale state from a killed (SIGKILL) earlier run
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Namespace
metadata:
  name: $NS
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
# temporary: removed on exit (trap). Only the labelled test pod in $NS, only 4317.
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: trackb-nsbind-allow
  namespace: observability
spec:
  podSelector:
    matchLabels: {app: otel-collector}
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels: {kubernetes.io/metadata.name: $NS}
          podSelector:
            matchLabels: {trackb-nsbind: "true"}
      ports:
        - {protocol: TCP, port: 4317}
YAML
k -n "$NS" delete deploy "$DEP" --ignore-not-found --wait=true >/dev/null
START=$(collector_lines)
# The sender retries (policy programming is not instant) until one export succeeds, then sleeps.
k apply -f - >/dev/null <<YAML
apiVersion: apps/v1
kind: Deployment
metadata:
  name: $DEP
  namespace: $NS
spec:
  replicas: 1
  selector: {matchLabels: {app: $DEP}}
  template:
    metadata:
      labels: {app: $DEP, trackb-nsbind: "true"}
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        runAsGroup: 10001
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: sender
          image: $SENDER_IMAGE
          imagePullPolicy: Never
          command: ["sh", "-c"]
          args:
            - >-
              for i in 1 2 3 4 5 6 7 8 9 10; do
              o=\$(python /app/probe.py send-span --endpoint $COLLECTOR_ADDR
              --service $DEP --span-name $SPAN --timeout 5);
              echo "\$o"; case "\$o" in *'"ok": true'*) break ;; esac; sleep 3; done;
              exec sleep infinity
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
YAML
k -n "$NS" rollout status deploy/"$DEP" --timeout=180s >/dev/null
POD=$(k -n "$NS" get pod -l app="$DEP" --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
SENT=""
for _ in $(seq 40); do
  SENT=$(k -n "$NS" logs "$POD" -c sender 2>/dev/null | grep '"ok": true' | tail -1 || true)
  [ -n "$SENT" ] && break; sleep 2
done
[ -n "$SENT" ] || SENT=$(k -n "$NS" logs "$POD" -c sender 2>/dev/null | tail -1 || true)
sleep 8   # batch timeout 5 s
collector_copy "$RUN/otlp-traces.jsonl"
"$PY" - "$RUN/otlp-traces.jsonl" "$START" "$SENT" "$POD" "$NS" "$DEP" "$SPAN" <<'PY' | tee "$RUN/result.json"
import json, sys
from provrca_bench.provrca import attribution as attr
from provrca_bench.trackb.g1 import ATTR, judged, load_sender_map
path, start, sent, pod, ns, dep, span = sys.argv[1:8]
sent = json.loads(sent) if sent.startswith("{") else {"ok": False, "raw": sent}
rows = judged(path, int(start), load_sender_map())
got = rows[rows.operationName == span]
# the sender may retry after a timed-out but delivered attempt: every row must satisfy the checks
allr = lambda f: len(got) >= 1 and all(f(r) for _, r in got.iterrows())
# positive control (senior review, required): over the same window, `ob` spans still get their
# deployment as sender, so UNATTRIBUTED above is the namespace binding, not a transform that
# attributes nobody
ob = rows[(rows["k8s.namespace.name"] == "ob") & rows["k8s.deployment.name"].fillna("").ne("")]
checks = {
  "send_accepted_through_temporary_allowance": bool(sent.get("ok")),
  "span_found_in_output": len(got) >= 1,
  # the collector did resolve the pod, so UNATTRIBUTED comes from the namespace binding,
  # not from a failed association
  "resolved_to_outsider_pod": allr(lambda r: r["k8s.pod.name"] == pod
      and r["k8s.namespace.name"] == ns and r["k8s.deployment.name"] == dep),
  "claim_is_real_service": allr(lambda r: r["serviceName"] == dep) and dep in load_sender_map(),
  "sender_UNATTRIBUTED": allr(lambda r: r["sender"] == attr.UNATTRIBUTED),
  "rejected_ATTR_MISMATCH_sender_unattributed": allr(lambda r: r["reason"] == ATTR
      and r["detail"] == attr.SENDER_UNATTRIBUTED),
  "positive_control_ob_spans_keep_their_sender": len(ob) > 0
      and bool((ob["sender"] == ob["k8s.deployment.name"]).all()),
}
cols = ["spanID", "serviceName", "sender", "k8s.deployment.name", "k8s.pod.name",
        "k8s.namespace.name", "reason", "detail"]
res = {"test": "namespace binding (fix 3)", "namespace": ns, "deployment": dep, "sending_pod": pod,
       "sent": sent, "rows": got[cols].to_dict("records"),
       "positive_control": {"ob_rows": int(len(ob)),
                            "ob_rows_sender_mismatch": int((ob["sender"] != ob["k8s.deployment.name"]).sum())},
       "checks": {k: bool(v) for k, v in checks.items()},
       "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(res, indent=1, default=str))
sys.exit(0 if res["result"] == "pass" else 1)
PY
