#!/usr/bin/env bash
# G1-T5: after `terraform destroy`, nothing of the Track B platform is left on the host.
# Run it after scripts/down.sh. Prints one JSON object; exit 0 on pass, 1 on fail.
#   checks: k3d cluster list; docker containers, volumes, networks named/labelled for the
#   cluster; the kubeconfig context; the terraform state.
. "$(dirname "$0")/lib.sh"
python3 - "$CLUSTER" "$TRACKB/terraform" <<'PY'
import json, subprocess, sys
cluster, tfdir = sys.argv[1], sys.argv[2]
def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()
checks = {}
rc, out, err = run(["k3d", "cluster", "list", "-o", "json"])
names = [c["name"] for c in json.loads(out or "[]")] if rc == 0 else None
checks["k3d_cluster_list"] = {"left": [n for n in (names or []) if n == cluster], "rc": rc}
rc, out, _ = run(["docker", "ps", "-a", "--filter", f"label=k3d.cluster={cluster}", "--format", "{{.Names}}"])
by_label = out.split() if out else []
rc2, out2, _ = run(["docker", "ps", "-a", "--format", "{{.Names}}"])
by_name = [n for n in out2.split() if n.startswith(f"k3d-{cluster}")]
checks["docker_containers"] = {"left": sorted(set(by_label + by_name)), "rc": rc}
rc, out, _ = run(["docker", "volume", "ls", "--format", "{{.Name}}"])
checks["docker_volumes"] = {"left": [v for v in out.split() if v.startswith(f"k3d-{cluster}")], "rc": rc}
rc, out, _ = run(["docker", "network", "ls", "--format", "{{.Name}}"])
checks["docker_networks"] = {"left": [n for n in out.split() if n.startswith(f"k3d-{cluster}")], "rc": rc}
rc, out, _ = run(["kubectl", "config", "get-contexts", "-o", "name"])
checks["kubeconfig_context"] = {"left": [c for c in out.split() if c == f"k3d-{cluster}"], "rc": rc}
rc, out, _ = run(["terraform", f"-chdir={tfdir}", "state", "list"])
checks["terraform_state"] = {"left": out.split() if out else [], "rc": rc}
for c in checks.values():
    c["pass"] = c["rc"] == 0 and not c["left"]
result = {"test": "G1-T5", "cluster": cluster, "checks": checks,
          "result": "pass" if all(c["pass"] for c in checks.values()) else "fail"}
print(json.dumps(result, indent=1))
sys.exit(0 if result["result"] == "pass" else 1)
PY
