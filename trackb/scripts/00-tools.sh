#!/usr/bin/env bash
# Fetch the pinned tools that the worker does not already have, into ~/trackb-cache:
#   kubectl matching the cluster minor, the Istio release tarball (for its helm charts), and the
#   Prometheus and Chaos Mesh charts.
# Idempotent; verifies checksums.
. "$(dirname "$0")/lib.sh"
mkdir -p "$CACHE/bin"

if ! "$CACHE/bin/kubectl" version --client 2>/dev/null | grep -q "$KUBECTL_VERSION"; then
  log "kubectl $KUBECTL_VERSION"
  base="https://dl.k8s.io/release/$KUBECTL_VERSION/bin/linux/amd64"
  curl -fsSL --retry 3 -o "$CACHE/kubectl.tmp" "$base/kubectl"
  want=$(curl -fsSL --retry 3 "$base/kubectl.sha256")
  echo "$want  $CACHE/kubectl.tmp" | sha256sum -c -
  install -m 0755 "$CACHE/kubectl.tmp" "$CACHE/bin/kubectl" && rm -f "$CACHE/kubectl.tmp"
fi
kubectl version --client | head -1

if [ ! -d "$ISTIO_DIR/manifests/charts" ]; then
  log "istio $ISTIO_VERSION release tarball"
  tgz="$CACHE/istio-$ISTIO_VERSION-linux-amd64.tar.gz"
  [ -f "$tgz" ] || curl -fsSL --retry 3 --max-time 600 -o "$tgz" "$ISTIO_TARBALL_URL"
  echo "$ISTIO_TARBALL_SHA256  $tgz" | sha256sum -c -
  tar -xzf "$tgz" -C "$CACHE"
fi
ls "$ISTIO_DIR/manifests/charts"

PROM_TGZ="$CACHE/prometheus-$PROM_CHART_VERSION.tgz"
if ! echo "$PROM_CHART_SHA256  $PROM_TGZ" | sha256sum -c --status - 2>/dev/null; then
  log "prometheus chart $PROM_CHART_VERSION"
  helm repo add prometheus-community "$PROM_CHART_REPO" >/dev/null 2>&1 || true
  helm repo update prometheus-community >/dev/null
  for i in 1 2 3 4 5; do   # GitHub release-asset downloads time out now and then
    timeout 180 helm pull "$PROM_CHART" --version "$PROM_CHART_VERSION" -d "$CACHE" && break
    echo "helm pull failed (attempt $i), retrying" >&2; sleep 10
  done
  echo "$PROM_CHART_SHA256  $PROM_TGZ" | sha256sum -c -
fi

CHAOS_TGZ="$CACHE/chaos-mesh-$CHAOS_CHART_VERSION.tgz"
if ! echo "$CHAOS_CHART_SHA256  $CHAOS_TGZ" | sha256sum -c --status - 2>/dev/null; then
  log "chaos-mesh chart $CHAOS_CHART_VERSION"
  curl -fsSL --retry 3 -o "$CHAOS_TGZ" "$CHAOS_CHART_REPO/chaos-mesh-$CHAOS_CHART_VERSION.tgz"
  echo "$CHAOS_CHART_SHA256  $CHAOS_TGZ" | sha256sum -c -
fi

for b in docker k3d helm terraform; do command -v "$b" >/dev/null || { echo "missing $b" >&2; exit 1; }; done
k3d version | head -1
helm version --short
terraform version | head -1
