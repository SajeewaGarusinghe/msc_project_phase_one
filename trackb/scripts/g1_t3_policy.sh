#!/usr/bin/env bash
# G1-T3: NetworkPolicy isolates the collector. A pod in namespace `outsider` cannot open
# otel-collector.observability:4317 (TCP, and an OTLP export fails); a pod in `ob` can
# (positive control, so a dead collector cannot pass the negative test). The negative case only
# counts as blocked if the name resolved (a DNS failure would be a false pass).
# Prints one JSON object; exit 0 on pass, 1 on fail.
. "$(dirname "$0")/lib.sh"
need_cluster
H=otel-collector.observability.svc.cluster.local
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Namespace
metadata:
  name: outsider
  labels:
    pod-security.kubernetes.io/enforce: restricted
YAML
o_tcp=$(run_probe outsider g1t3-out-tcp "" tcp --host $H --port 4317 --timeout 5)
o_otlp=$(run_probe outsider g1t3-out-otlp "" send-span --endpoint $H:4317 --service g1t3-outsider \
         --span-name g1t3-outsider --timeout 8)
i_tcp=$(run_probe ob g1t3-ob-tcp 4317 tcp --host $H --port 4317 --timeout 5)
i_otlp=$(run_probe ob g1t3-ob-otlp 4317 send-span --endpoint $H:4317 --service g1t3-ob \
         --span-name g1t3-ob --timeout 8)
python3 - "$o_tcp" "$o_otlp" "$i_tcp" "$i_otlp" <<'PY'
import json, sys
o_tcp, o_otlp, i_tcp, i_otlp = (json.loads(x) for x in sys.argv[1:])
dns_fail = lambda r: "gaierror" in r.get("error", "") or "Name or service" in r.get("error", "")
checks = {
  "outsider_tcp_blocked": (not o_tcp["connected"]) and not dns_fail(o_tcp),
  "outsider_otlp_fails": not o_otlp["ok"],
  "ob_tcp_connects": i_tcp["connected"],
  "ob_otlp_accepted": i_otlp["ok"],
}
r = {"test": "G1-T3", "checks": checks,
     "observed": {"outsider_tcp": o_tcp, "outsider_otlp": o_otlp, "ob_tcp": i_tcp, "ob_otlp": i_otlp},
     "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(r, indent=1))
sys.exit(0 if r["result"] == "pass" else 1)
PY
