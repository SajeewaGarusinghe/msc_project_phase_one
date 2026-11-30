#!/usr/bin/env bash
# Online Boutique v0.9.0 (vendored upstream manifest + kustomize overlay) into namespace `ob`.
. "$(dirname "$0")/lib.sh"
(cd "$TRACKB/manifests/ob/upstream" && sha256sum -c SHA256SUMS)
grep -q "$OB_MANIFEST_SHA256" "$TRACKB/manifests/ob/upstream/SHA256SUMS"
log "online boutique $OB_VERSION"
k apply -k "$TRACKB/manifests/ob"
for d in $(k -n ob get deploy -o name); do k -n ob rollout status "$d" --timeout=600s; done
k -n ob get pods -o wide
