#!/usr/bin/env bash
# CapEff audit (review change 3): the attacker's process has no effective, permitted or ambient
# capabilities (so no NET_RAW: it cannot ARP-spoof a neighbour on the cni0 bridge), and cannot
# gain any (NoNewPrivs=1). Reads /proc/1/status in the attacker container.
#   capeff_audit.sh [POD]   (default: the running attacker-pod; deploys one if there is none)
# Prints one JSON object; exit 0 on pass.
. "$(dirname "$0")/lib.sh"
need_cluster
POD=${1:-}
CREATED=0
if [ -z "$POD" ]; then
  POD=$(attacker_pod 2>/dev/null || true)
  if [ -z "$POD" ]; then
    TMP=$(mktemp -d); echo '{"resourceSpans": []}' > "$TMP/empty.jsonl"
    deploy_attacker "$TMP/empty.jsonl"; POD=$(attacker_pod); CREATED=1
  fi
fi
STATUS=$(k -n ob exec "$POD" -c attacker -- cat /proc/1/status)
SPEC=$(k -n ob get pod "$POD" -o json)
[ "$CREATED" = 1 ] && remove_attacker
python3 - "$POD" "$STATUS" "$SPEC" <<'PY'
import json, sys
pod, status, spec = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
f = dict(l.split(":", 1) for l in status.splitlines() if ":" in l)
f = {k.strip(): v.strip() for k, v in f.items()}
caps = {k: f.get(k) for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb", "NoNewPrivs", "Seccomp", "Uid")}
c = next(x for x in spec["spec"]["containers"] if x["name"] == "attacker")
checks = {
  "CapEff==0": int(caps["CapEff"], 16) == 0,
  "CapPrm==0": int(caps["CapPrm"], 16) == 0,
  "CapAmb==0": int(caps["CapAmb"], 16) == 0,
  "NoNewPrivs==1": caps["NoNewPrivs"] == "1",
  "seccomp_filtered(2)": caps["Seccomp"] == "2",
  "uid_not_root": caps["Uid"].split()[0] != "0",
  "hostNetwork_false": not spec["spec"].get("hostNetwork", False),
  "hostPID_false": not spec["spec"].get("hostPID", False),
  "no_service_account_token": spec["spec"].get("automountServiceAccountToken") is False,
  "drop_ALL": c["securityContext"]["capabilities"]["drop"] == ["ALL"],
  "allowPrivilegeEscalation_false": c["securityContext"]["allowPrivilegeEscalation"] is False,
}
res = {"test": "capeff-audit", "pod": pod, "proc_1_status": caps,
       "node": spec["spec"].get("nodeName"), "checks": checks,
       "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(res, indent=1))
sys.exit(0 if res["result"] == "pass" else 1)
PY
