#!/usr/bin/env bash
# Install everything inside the cluster, in order. Called by terraform (terraform_data.platform);
# each step is idempotent, so it can also be re-run by hand.
. "$(dirname "$0")/lib.sh"
need_cluster
d="$(dirname "$0")"
"$d/00-tools.sh"
log "namespaces (PSA levels, injection labels)"
k apply -f "$TRACKB/manifests/platform/namespaces.yaml"
"$d/21-istio.sh"
"$d/22-prometheus.sh"
"$d/23-collector.sh"
"$d/24-test-image.sh"
"$d/25-ob.sh"
"$d/26-chaos-mesh.sh"
"$d/record-digests.sh"
