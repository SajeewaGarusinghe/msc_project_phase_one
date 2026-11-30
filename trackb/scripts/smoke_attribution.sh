#!/usr/bin/env bash
# Smoke test (review mitigation 3): with the mesh on and outbound 4317 excluded from the
# sidecars, the collector associates every span with its sending pod by connection.
# Restarts the collector for a clean file, lets the load generator run WINDOW seconds
# (default 180), copies the file out and checks:
#   * spans arrive from every Online Boutique service that emits spans in v0.9.0 (the 7 seen
#     in the G0 spike and in RE2-OB's traces);
#   * every span's provrca.sender is not UNATTRIBUTED and equals the deployment that runs the
#     claimed service (frontendservice -> frontend, otherwise the same name), in namespace ob;
#   * provrca.claimed_service equals service.name.
# Prints one JSON object; exit 0 on pass, 1 on fail.
. "$(dirname "$0")/lib.sh"
need_cluster
WINDOW=${WINDOW:-180}
RUN="$OUT/smoke-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
for d in $(k -n ob get deploy -o name); do k -n ob rollout status "$d" --timeout=300s >/dev/null; done
log "restarting the collector for a clean file"
k -n observability rollout restart deploy/otel-collector >/dev/null
k -n observability rollout status deploy/otel-collector --timeout=300s >/dev/null
log "capturing ${WINDOW}s of load-generator traffic"
sleep "$WINDOW"
sleep 8   # one more batch timeout so the last batch is flushed
POD=$(k -n observability get pod -l app=otel-collector --field-selector=status.phase=Running \
      -o jsonpath='{.items[0].metadata.name}')
k -n observability exec "$POD" -c filereader -- cat /data/otlp-traces.jsonl > "$RUN/otlp-traces.jsonl"
k -n ob get pods -o wide > "$RUN/pods.txt"
python3 "$TRACKB/scripts/collector_file.py" "$RUN/otlp-traces.jsonl" > "$RUN/summary.json"
python3 - "$RUN" "$WINDOW" <<'PY'
import json, sys
run, window = sys.argv[1], int(sys.argv[2])
rows = json.load(open(f"{run}/summary.json"))
expected = ["checkoutservice", "currencyservice", "emailservice", "frontendservice",
            "paymentservice", "productcatalogservice", "recommendationservice"]
deploy_of = lambda svc: "frontend" if svc == "frontendservice" else svc
seen = sorted({r["service.name"] for r in rows})
bad = [r for r in rows if not (r["provrca.sender"] not in (None, "UNATTRIBUTED")
                               and r["provrca.sender"] == deploy_of(r["service.name"])
                               and r["k8s.deployment.name"] == r["provrca.sender"]
                               and r["k8s.namespace.name"] == "ob"
                               and r["provrca.claimed_service"] == r["service.name"])]
total = sum(r["spans"] for r in rows)
checks = {
  "spans_captured": total > 0,
  "every_expected_service_present": all(s in seen for s in expected),
  "every_span_attributed_to_its_deployment": not bad,
}
res = {"test": "smoke-attribution", "window_s": window, "file": f"{run}/otlp-traces.jsonl",
       "spans": total, "services_seen": seen,
       "missing_expected": [s for s in expected if s not in seen],
       "unattributed_or_mismatched_spans": sum(r["spans"] for r in bad),
       "by_identity": rows, "checks": checks,
       "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(res, indent=1))
sys.exit(0 if res["result"] == "pass" else 1)
PY
