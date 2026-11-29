#!/usr/bin/env bash
# Negative control for strip_check.sh: shows the check can fail. Temporarily runs the collector
# WITHOUT transform/strip, runs strip_check.sh (expected: fail, because k8s_attributes keeps the
# client's non-empty k8s.* values and the sender becomes the forged "frontend"), then restores
# the real collector from manifests/collector. Prints strip_check's JSON with a wrapper verdict.
. "$(dirname "$0")/lib.sh"
need_cluster
sed -e 's/processors: \[transform\/strip, /processors: [/' "$TRACKB/manifests/collector/config.yaml" > "$OUT/config-nostrip.yaml"
grep -q 'processors: \[k8s_attributes' "$OUT/config-nostrip.yaml"
k -n observability create configmap otel-collector-config-nostrip --from-file=config.yaml="$OUT/config-nostrip.yaml" \
  --dry-run=client -o yaml | k apply -f - >/dev/null
k -n observability patch deploy otel-collector --type=json -p \
  '[{"op":"replace","path":"/spec/template/spec/volumes/0/configMap/name","value":"otel-collector-config-nostrip"}]' >/dev/null
k -n observability rollout status deploy/otel-collector --timeout=180s >/dev/null
set +e; inner=$("$TRACKB/scripts/strip_check.sh"); set -e
log "restoring the real collector"
k apply -k "$TRACKB/manifests/collector" >/dev/null
k -n observability rollout status deploy/otel-collector --timeout=180s >/dev/null
k -n observability delete configmap otel-collector-config-nostrip >/dev/null
python3 - "$inner" <<'PY'
import json, sys
inner = json.loads(sys.argv[1])
r = {"test": "strip-check-negative-control", "strip_check_without_strip": inner["result"],
     "output_resource_without_strip": inner["output_resource"],
     "result": "pass" if inner["result"] == "fail" else "fail"}
print(json.dumps(r, indent=1))
sys.exit(0 if r["result"] == "pass" else 1)
PY
