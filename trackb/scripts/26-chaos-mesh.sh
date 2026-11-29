#!/usr/bin/env bash
# Chaos Mesh (increment 5) in namespace `chaos-mesh`: controller + chaos-daemon DaemonSet, using
# k3s's containerd. chaos-daemon is privileged by design (it enters target pods' namespaces and
# cgroups), so its namespace has no PSS enforcement. Only namespaces annotated
# chaos-mesh.org/inject=enabled can be targeted (enableFilterNamespace): that is `ob` only.
. "$(dirname "$0")/lib.sh"
helm_unstick chaos-mesh chaos-mesh
log "chaos-mesh chart $CHAOS_CHART_VERSION"
helm --kube-context "$CTX" upgrade --install chaos-mesh "$CACHE/chaos-mesh-$CHAOS_CHART_VERSION.tgz" \
  -n chaos-mesh --create-namespace -f "$TRACKB/helm/chaos-mesh.yaml" --wait --timeout 10m
k annotate ns ob chaos-mesh.org/inject=enabled --overwrite
k -n chaos-mesh get pods -o wide
