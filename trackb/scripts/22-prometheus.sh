#!/usr/bin/env bash
# Prometheus in `monitoring`: 15 s scrape of the Envoy sidecars and kubelet cAdvisor; no
# Pushgateway, no alertmanager, no admin API, no lifecycle API; ingress from `ob` denied.
. "$(dirname "$0")/lib.sh"
helm_unstick prometheus monitoring
log "prometheus chart $PROM_CHART_VERSION"
# The lifecycle API and its configmap-reload sidecar are off (fix 6), so a values change must roll
# the pod: the values file's sha256 is a pod annotation.
VALUES_SHA=$(sha256sum "$TRACKB/helm/prometheus.yaml" | cut -c1-16)-$PROM_CHART_VERSION   # a chart bump rolls the pod too
helm --kube-context "$CTX" upgrade --install prometheus "$CACHE/prometheus-$PROM_CHART_VERSION.tgz" \
  -n monitoring -f "$TRACKB/helm/prometheus.yaml" --set-string "server.podAnnotations.checksum/values=$VALUES_SHA" \
  --wait --timeout 5m
k apply -f "$TRACKB/manifests/platform/monitoring-networkpolicy.yaml"
k -n monitoring get pods,svc
