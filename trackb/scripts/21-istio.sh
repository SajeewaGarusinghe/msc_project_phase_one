#!/usr/bin/env bash
# Istio (sidecar mode, istio-cni) from the verified release tarball's charts; mesh mTLS STRICT.
. "$(dirname "$0")/lib.sh"
C="$ISTIO_DIR/manifests/charts"
H=(helm --kube-context "$CTX")
helm_unstick istio-base istio-system
helm_unstick istio-cni istio-system
helm_unstick istiod istio-system
log "istio-base $ISTIO_VERSION"
"${H[@]}" upgrade --install istio-base "$C/base" -n istio-system --create-namespace \
  --set defaultRevision=default --wait
log "istio-cni $ISTIO_VERSION"
"${H[@]}" upgrade --install istio-cni "$C/istio-cni" -n istio-system \
  -f "$TRACKB/helm/istio-cni.yaml" --wait --timeout 5m
log "istiod $ISTIO_VERSION"
"${H[@]}" upgrade --install istiod "$C/istio-control/istio-discovery" -n istio-system \
  -f "$TRACKB/helm/istiod.yaml" --wait --timeout 5m
k -n istio-system rollout status ds/istio-cni-node --timeout=300s
log "mesh-wide PeerAuthentication STRICT"
k apply -f "$TRACKB/manifests/platform/mesh-peerauthentication.yaml"
k -n istio-system get pods -o wide
