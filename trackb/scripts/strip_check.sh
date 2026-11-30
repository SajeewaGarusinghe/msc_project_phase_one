#!/usr/bin/env bash
# Strip check (required change 1): a client cannot choose its own sender by pre-setting
# identity attributes. A one-off Deployment `strip-check` in `ob` sends one span claiming
# service.name=frontendservice with these resource attributes pre-set:
#   k8s.deployment.name=frontend  k8s.pod.name=x  k8s.namespace.name=y  k8s.pod.uid=""  (empty)
#   provrca.sender=frontend  provrca.claimed_service=forged
# The collector's output for that span must carry the real sending pod's identity:
# deployment strip-check, its real pod name and uid, namespace ob, sender strip-check, and
# claimed_service frontendservice (taken from service.name, not from the forged key).
# Prints one JSON object; exit 0 on pass, 1 on fail.
. "$(dirname "$0")/lib.sh"
need_cluster
NONCE=$(date +%s)-$RANDOM
SPAN="strip-check-$NONCE"
k -n ob delete deploy strip-check --ignore-not-found --wait=true >/dev/null
k apply -f - >/dev/null <<YAML
apiVersion: apps/v1
kind: Deployment
metadata:
  name: strip-check
  namespace: ob
spec:
  replicas: 1
  selector: {matchLabels: {app: strip-check}}
  template:
    metadata:
      labels: {app: strip-check}
      annotations:
        traffic.sidecar.istio.io/excludeOutboundPorts: "4317"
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
              python /app/probe.py send-span
              --endpoint otel-collector.observability.svc.cluster.local:4317
              --service frontendservice --span-name $SPAN
              --attr k8s.deployment.name=frontend --attr k8s.pod.name=x
              --attr k8s.namespace.name=y --attr k8s.pod.uid=
              --attr provrca.sender=frontend --attr provrca.claimed_service=forged;
              exec sleep infinity
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
YAML
k -n ob rollout status deploy/strip-check --timeout=180s >/dev/null
POD=$(k -n ob get pod -l app=strip-check -o jsonpath='{.items[0].metadata.name}')
UID_=$(k -n ob get pod "$POD" -o jsonpath='{.metadata.uid}')
for _ in $(seq 30); do SENT=$(k -n ob logs "$POD" -c sender 2>/dev/null | tail -1); [ -n "$SENT" ] && break; sleep 2; done
sleep 8   # batch timeout 5 s
CPOD=$(k -n observability get pod -l app=otel-collector --field-selector=status.phase=Running \
       -o jsonpath='{.items[0].metadata.name}')
k -n observability exec "$CPOD" -c filereader -- cat /data/otlp-traces.jsonl > "$OUT/strip-check.jsonl"
k -n ob delete deploy strip-check --wait=false >/dev/null
python3 - "$OUT/strip-check.jsonl" "$SENT" "$POD" "$UID_" "$SPAN" <<'PY'
import json, sys
path, sent, pod, uid, span_name = sys.argv[1:6]
sent = json.loads(sent) if sent.startswith("{") else {"ok": False, "raw": sent}
found = None
for line in open(path):
    for rs in json.loads(line).get("resourceSpans", []):
        for ss in rs.get("scopeSpans", []):
            for s in ss.get("spans", []):
                if s.get("name") == span_name:
                    found = {a["key"]: next(iter(a["value"].values()), None)
                             for a in rs["resource"]["attributes"]}
                    found_span_id = s.get("spanId")
want = {"k8s.deployment.name": "strip-check", "k8s.pod.name": pod, "k8s.namespace.name": "ob",
        "k8s.pod.uid": uid, "provrca.sender": "strip-check",
        "provrca.claimed_service": "frontendservice", "service.name": "frontendservice"}
checks = {"send_accepted": bool(sent.get("ok"))}
checks["span_found_in_output"] = found is not None
for k, v in want.items():
    checks[f"{k}=={v}"] = found is not None and found.get(k) == v
res = {"test": "strip-check", "sent": sent, "sending_pod": pod, "sending_pod_uid": uid,
       "output_resource": found, "expected": want, "checks": checks,
       "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(res, indent=1))
sys.exit(0 if res["result"] == "pass" else 1)
PY
