#!/usr/bin/env bash
# The secured OTel collector in `observability` (no sidecar), its RBAC and NetworkPolicies.
. "$(dirname "$0")/lib.sh"
log "otel collector"
k apply -k "$TRACKB/manifests/collector"
k -n observability rollout status deploy/otel-collector --timeout=300s
