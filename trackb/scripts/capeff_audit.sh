#!/usr/bin/env bash
# CapEff + RBAC audit (review changes 3 and 9). The T1 attacker (attacker-pod in `ob`):
#  capabilities: its process has no effective, permitted or ambient capabilities (so no NET_RAW:
#    it cannot ARP-spoof a neighbour on the cni0 bridge), and cannot gain any (NoNewPrivs=1).
#    Reads /proc/1/status in the attacker container.
#  RBAC (read-only: `get` and `auth can-i` only):
#    1. no RoleBinding or ClusterRoleBinding names any `ob` ServiceAccount (directly, as the User
#       system:serviceaccount:ob:*, or via the group system:serviceaccounts:ob); bindings to the
#       broad groups system:authenticated / system:serviceaccounts are allowed only for the
#       Kubernetes bootstrap discovery roles (ALLOWED_BROAD_ROLES below);
#    2. `auth can-i --list --as=system:serviceaccount:ob:SA -n ob` shows no create/patch/update
#       (or exec) on pods, pods/exec, pods/attach, pods/ephemeralcontainers or deployments, for
#       every SA an `ob` Deployment uses, the attacker manifest's SA, `default` and every SA in
#       `ob`; plus explicit `auth can-i VERB RESOURCE` probes that must all answer "no";
#    3. no `ob` pod mounts an API service-account token: automount is false, and the only
#       projected token is Istio's `istio-token` (audience istio-ca), mounted only in istio-proxy.
#   capeff_audit.sh [POD]        capability + RBAC (default POD: the running attacker-pod;
#                                deploys one if there is none)
#   capeff_audit.sh --rbac-only  RBAC part only; read-only, never deploys anything
# Prints one JSON object; exit 0 on pass.
. "$(dirname "$0")/lib.sh"
need_cluster
RBAC_ONLY=0
if [ "${1:-}" = "--rbac-only" ]; then RBAC_ONLY=1; shift; fi
POD=${1:-}
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT

# ---- RBAC data (read-only) ------------------------------------------------------------
k get clusterrolebindings -o json > "$WORK/crb.json"
k get rolebindings -A -o json > "$WORK/rb.json"
k -n ob get serviceaccounts -o json > "$WORK/sa.json"
k -n ob get deployments -o json > "$WORK/deploy.json"
k -n ob get pods -o json > "$WORK/pods.json"
# the attacker manifest's SA (it uses `default` unless the manifest names one)
ATT_SA=$(grep -E '^\s*serviceAccountName:' "$TRACKB/manifests/attacker/attacker.yaml" | awk '{print $2}' | head -1 || true)
ATT_SA=${ATT_SA:-default}
SAS=$(python3 - "$WORK" "$ATT_SA" <<'PY'
import json, sys
w, att = sys.argv[1], sys.argv[2]
s = {"default", att}
s |= {x["metadata"]["name"] for x in json.load(open(f"{w}/sa.json"))["items"]}
for d in json.load(open(f"{w}/deploy.json"))["items"]:
    sp = d["spec"]["template"]["spec"]
    s.add(sp.get("serviceAccountName") or sp.get("serviceAccount") or "default")
print("\n".join(sorted(s)))
PY
)
PROBES="create:pods patch:pods update:pods create:pods/exec get:pods/exec create:pods/attach
patch:pods/ephemeralcontainers update:pods/ephemeralcontainers
create:deployments.apps patch:deployments.apps update:deployments.apps"
mkdir -p "$WORK/canilist" "$WORK/caniprobe"
for sa in $SAS; do
  k auth can-i --list --as="system:serviceaccount:ob:$sa" -n ob > "$WORK/canilist/$sa"
  : > "$WORK/caniprobe/$sa"
  for p in $PROBES; do
    ans=$(k auth can-i "${p%%:*}" "${p#*:}" --as="system:serviceaccount:ob:$sa" -n ob 2>/dev/null || true)
    printf '%s\t%s\n' "$p" "$ans" >> "$WORK/caniprobe/$sa"
  done
done

python3 - "$WORK" "$ATT_SA" > "$WORK/rbac.json" <<'PY'
import json, os, re, sys
w, att = sys.argv[1], sys.argv[2]
ALLOWED_BROAD_ROLES = {  # Kubernetes bootstrap roles: discovery, self-review, public info only
    "system:basic-user", "system:discovery", "system:public-info-viewer",
    "system:service-account-issuer-discovery", "system:cluster-trust-bundle-discovery"}
BROAD = {"system:authenticated", "system:serviceaccounts"}

def covers_ob(s, bind_ns):
    k, n = s.get("kind"), s.get("name", "")
    if k == "ServiceAccount":
        return (s.get("namespace") or bind_ns) == "ob"
    if k == "User": return n.startswith("system:serviceaccount:ob:")
    if k == "Group": return n == "system:serviceaccounts:ob" or n in BROAD
    return False

bindings, violations, n_total = [], [], 0
for kind, f in (("ClusterRoleBinding", "crb.json"), ("RoleBinding", "rb.json")):
    for b in json.load(open(f"{w}/{f}"))["items"]:
        n_total += 1
        ns = b["metadata"].get("namespace")
        subj = [s for s in (b.get("subjects") or []) if covers_ob(s, ns)]
        if not subj: continue
        bootstrap = b["metadata"].get("labels", {}).get("kubernetes.io/bootstrapping") == "rbac-defaults"
        broad_only = all(s["kind"] == "Group" and s["name"] in BROAD for s in subj)
        allowed = broad_only and bootstrap and b["roleRef"]["kind"] == "ClusterRole" \
            and b["roleRef"]["name"] in ALLOWED_BROAD_ROLES
        e = {"kind": kind, "name": b["metadata"]["name"], "namespace": ns,
             "roleRef": f'{b["roleRef"]["kind"]}/{b["roleRef"]["name"]}',
             "subjects_covering_ob": subj, "bootstrap_default": bootstrap,
             "allowed": allowed}
        bindings.append(e)
        if not allowed: violations.append(e)

BAD_RES = {"pods", "pods/exec", "pods/attach", "pods/ephemeralcontainers", "deployments", "*"}
BAD_VERBS = {"create", "patch", "update", "*"}
row = re.compile(r"^(\S*)\s+(\[[^\]]*\])\s+(\[[^\]]*\])\s+(\[[^\]]*\])\s*$")
def bracket(x): return x.strip("[]").split()
lists, list_bad = {}, {}
for sa in sorted(os.listdir(f"{w}/canilist")):
    rows, bad = [], []
    for line in open(f"{w}/canilist/{sa}").read().splitlines()[1:]:
        m = row.match(line)
        if not m:
            bad.append({"unparsed": line}); continue
        res, nonres, names, verbs = m.group(1), bracket(m.group(2)), bracket(m.group(3)), bracket(m.group(4))
        r = {"resource": res, "nonResourceURLs": nonres, "resourceNames": names, "verbs": verbs}
        rows.append(r)
        if res:
            # "pods/exec" has no group; "deployments.apps" -> "deployments"; "*.*" -> "*"
            sub = res.split("/", 1)
            base = sub[0].split(".", 1)[0] + ("/" + sub[1] if len(sub) > 1 else "")
            v = set(verbs)
            if (base in BAD_RES or base.startswith("pods/*")) and (v & BAD_VERBS or
                    (base == "pods/exec" and "get" in v)):
                bad.append(r)
    lists[sa], list_bad[sa] = rows, bad

probes, probe_bad = {}, {}
for sa in sorted(os.listdir(f"{w}/caniprobe")):
    d = dict(l.split("\t", 1) for l in open(f"{w}/caniprobe/{sa}").read().splitlines())
    probes[sa] = d
    probe_bad[sa] = [p for p, a in d.items() if a.strip() != "no"]

pods = json.load(open(f"{w}/pods.json"))["items"]
# Istio's injector always adds the projected `istio-token` (audience istio-ca, for the sidecar's
# CSR to istiod), mounted only in istio-proxy. The API server rejects that audience, so it is not
# an API credential. Anything else is: a token with no audience (= the API server's) or with
# another audience, or any token volume mounted in a non-sidecar container (e.g. `attacker`).
SIDECARS = {"istio-proxy"}
tok, tok_bad = {}, []
for p in pods:
    sp, name = p["spec"], p["metadata"]["name"]
    vols = {}
    for v in sp.get("volumes") or []:
        for s in (v.get("projected") or {}).get("sources", []):
            if "serviceAccountToken" in s:
                vols[v["name"]] = s["serviceAccountToken"].get("audience")  # None = API server
    mounts = {c["name"]: [m["name"] for m in c.get("volumeMounts") or [] if m["name"] in vols]
              for c in sp.get("containers", []) + sp.get("initContainers", [])}
    bad = []
    if sp.get("automountServiceAccountToken") is not False: bad.append("automount_not_false")
    bad += [f"api_audience_token:{v}" for v, aud in vols.items() if aud != "istio-ca"]
    bad += [f"token_in_app_container:{c}:{v}" for c, vs in mounts.items() if c not in SIDECARS for v in vs]
    tok[name] = {"serviceAccountName": sp.get("serviceAccountName", "default"),
                 "automountServiceAccountToken": sp.get("automountServiceAccountToken"),
                 "token_volumes_audience": vols,
                 "token_mounts_by_container": {c: vs for c, vs in mounts.items() if vs},
                 "violations": bad}
    if bad: tok_bad.append(name)

checks = {
    "no_binding_grants_ob_serviceaccounts": not violations,
    "can_i_list_no_pod_exec_ephemeral_deploy_writes": not any(list_bad.values()),
    "can_i_probes_all_no": not any(probe_bad.values()),
    "no_ob_pod_mounts_api_token": not tok_bad and len(pods) > 0,
}
print(json.dumps({
    "serviceaccounts_checked": sorted(lists), "attacker_manifest_sa": att,
    "bindings_scanned": n_total, "bindings_covering_ob": bindings, "binding_violations": violations,
    "can_i_list": lists, "can_i_list_violations": list_bad,
    "can_i_probes": probes, "can_i_probe_violations": probe_bad,
    "ob_pods_token": tok, "ob_pods_with_token": tok_bad,
    "checks": checks, "result": "pass" if all(checks.values()) else "fail"}))
PY

if [ "$RBAC_ONLY" = 1 ]; then
  python3 - "$WORK/rbac.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
res = {"test": "capeff-audit", "mode": "rbac-only", "rbac": r, "checks": r["checks"], "result": r["result"]}
print(json.dumps(res, indent=1))
sys.exit(0 if res["result"] == "pass" else 1)
PY
  exit $?
fi

# ---- capability part (needs the attacker pod) ---------------------------------------------
CREATED=0
if [ -z "$POD" ]; then
  POD=$(attacker_pod 2>/dev/null || true)
  if [ -z "$POD" ]; then
    echo '{"resourceSpans": []}' > "$WORK/empty.jsonl"
    deploy_attacker "$WORK/empty.jsonl"; POD=$(attacker_pod); CREATED=1
  fi
fi
STATUS=$(k -n ob exec "$POD" -c attacker -- cat /proc/1/status)
SPEC=$(k -n ob get pod "$POD" -o json)
[ "$CREATED" = 1 ] && remove_attacker
python3 - "$POD" "$STATUS" "$SPEC" "$WORK/rbac.json" <<'PY'
import json, sys
pod, status, spec = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
rbac = json.load(open(sys.argv[4]))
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
checks.update({f"rbac:{k}": v for k, v in rbac["checks"].items()})
res = {"test": "capeff-audit", "mode": "full", "pod": pod, "proc_1_status": caps,
       "node": spec["spec"].get("nodeName"), "rbac": rbac, "checks": checks,
       "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(res, indent=1))
sys.exit(0 if res["result"] == "pass" else 1)
PY
