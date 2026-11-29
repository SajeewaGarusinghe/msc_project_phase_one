#!/usr/bin/env bash
# G1-T3b (required change 4): the metrics writer cannot be reached or forged from `ob`.
#   * a pod in `ob` cannot reach Prometheus: neither the Service (:80) nor the pod IP (:9090);
#   * there is no Pushgateway: no Service or pod with that name in any namespace, nothing listens
#     on :9091 at the Prometheus pod, and the `ob` pod cannot reach :9091 either;
#   * positive control: from namespace `outsider` the same Prometheus answers on :9090, and its
#     admin API is disabled (POST /api/v1/admin/tsdb/snapshot is refused);
#   * the lifecycle API is disabled (fix 6): POST /-/reload from `outsider` is refused (not 200).
#     POST /-/quit is probed only after /-/reload answered 403 "Lifecycle API is not enabled.":
#     Prometheus gates both endpoints on the same --web.enable-lifecycle flag (web.go), so that
#     answer proves /-/quit is the same 403 stub and the probe cannot stop Prometheus. If lifecycle
#     were on, /-/quit would kill the metrics writer, so it is then skipped (and the check fails on
#     /-/reload alone). Prometheus must still answer afterwards.
# The `ob` probe excludes 80,9090,9091 from its sidecar so its connects are real ones.
# Prints one JSON object; exit 0 on pass, 1 on fail.
. "$(dirname "$0")/lib.sh"
need_cluster
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Namespace
metadata:
  name: outsider
  labels:
    pod-security.kubernetes.io/enforce: restricted
YAML
SVC=prometheus-server.monitoring.svc.cluster.local
PIP=$(k -n monitoring get pod -l app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server \
      -o jsonpath='{.items[0].status.podIP}')
[ -n "$PIP" ] || { echo '{"test":"G1-T3b","result":"fail","error":"no prometheus pod"}'; exit 1; }
ob_svc=$(run_probe ob g1t3b-ob-svc 80,9090,9091 tcp --host $SVC --port 80 --timeout 5)
ob_pod=$(run_probe ob g1t3b-ob-pod 80,9090,9091 tcp --host "$PIP" --port 9090 --timeout 5)
ob_pg=$(run_probe ob g1t3b-ob-pg 80,9090,9091 tcp --host "$PIP" --port 9091 --timeout 5)
ob_http=$(run_probe ob g1t3b-ob-http "" http --url "http://$SVC/api/v1/status/buildinfo" --timeout 5)
out_pod=$(run_probe outsider g1t3b-out-pod "" http --url "http://$PIP:9090/api/v1/status/buildinfo" --timeout 5)
out_pg=$(run_probe outsider g1t3b-out-pg "" tcp --host "$PIP" --port 9091 --timeout 5)
out_admin=$(run_probe outsider g1t3b-out-admin "" http --method POST \
            --url "http://$PIP:9090/api/v1/admin/tsdb/snapshot" --timeout 5)
out_reload=$(run_probe outsider g1t3b-out-reload "" http --method POST --url "http://$PIP:9090/-/reload" --timeout 5)
lifecycle_stub() {   # 403 with Prometheus's "lifecycle disabled" body
  python3 -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if r.get("status")==403 and "Lifecycle API is not enabled" in r.get("body","") else 1)' "$1"
}
if lifecycle_stub "$out_reload"; then
  out_quit=$(run_probe outsider g1t3b-out-quit "" http --method POST --url "http://$PIP:9090/-/quit" --timeout 5)
else
  out_quit='{"skipped": true, "why": "/-/reload was not the lifecycle-disabled 403; /-/quit could stop Prometheus"}'
fi
out_after=$(run_probe outsider g1t3b-out-after "" http --url "http://$PIP:9090/api/v1/status/buildinfo" --timeout 5)
pg_objects=$(k get svc,pods -A -o name | grep -ci pushgateway || true)
python3 - "$ob_svc" "$ob_pod" "$ob_pg" "$ob_http" "$out_pod" "$out_pg" "$out_admin" "$pg_objects" \
  "$out_reload" "$out_quit" "$out_after" <<'PY'
import json, sys
ob_svc, ob_pod, ob_pg, ob_http, out_pod, out_pg, out_admin = (json.loads(x) for x in sys.argv[1:8])
pg_objects = int(sys.argv[8])
out_reload, out_quit, out_after = (json.loads(x) for x in sys.argv[9:12])
lc_stub = lambda r: bool(r.get("responded")) and r.get("status") == 403 and "Lifecycle API is not enabled" in r.get("body", "")
prom_answer = lambda r: r.get("responded") and r.get("status") == 200 and '"status":"success"' in r.get("body", "")
checks = {
  "ob_cannot_connect_prometheus_service_80": not ob_svc["connected"],
  "ob_cannot_connect_prometheus_pod_9090": not ob_pod["connected"],
  "ob_cannot_connect_pod_9091": not ob_pg["connected"],
  "ob_via_sidecar_gets_no_prometheus_answer": not prom_answer(ob_http),
  "no_pushgateway_service_or_pod": pg_objects == 0,
  "nothing_listens_on_9091_from_allowed_ns": not out_pg["connected"],
  "positive_control_outsider_reaches_prometheus": bool(prom_answer(out_pod)),
  "admin_api_disabled": out_admin.get("responded") and out_admin.get("status") != 200,
  # same predicate as the stub gate (senior review): 403 with Prometheus's lifecycle-off body; a 500
  # from a reload of a bad config would otherwise read as "refused" with lifecycle on
  "lifecycle_reload_refused": lc_stub(out_reload),
  "lifecycle_quit_refused": lc_stub(out_quit),
  "prometheus_still_answers_after_lifecycle_probes": bool(prom_answer(out_after)),
}
r = {"test": "G1-T3b", "checks": checks,
     "observed": {"ob_svc_80": ob_svc, "ob_pod_9090": ob_pod, "ob_pod_9091": ob_pg,
                  "ob_http_via_sidecar": ob_http, "outsider_pod_9090": out_pod,
                  "outsider_pod_9091": out_pg, "outsider_admin_snapshot": out_admin,
                  "outsider_lifecycle_reload": out_reload, "outsider_lifecycle_quit": out_quit,
                  "outsider_after_lifecycle_probes": out_after,
                  "pushgateway_objects": pg_objects},
     "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(r, indent=1))
sys.exit(0 if r["result"] == "pass" else 1)
PY
