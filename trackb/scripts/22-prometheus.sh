#!/usr/bin/env bash
# Prometheus in `monitoring`: 15 s scrape of the Envoy sidecars and kubelet cAdvisor; no
# Pushgateway, no alertmanager, no admin API; ingress from `ob` denied.
. "$(dirname "$0")/lib.sh"
helm_unstick prometheus monitoring
log "prometheus chart $PROM_CHART_VERSION"
helm --kube-context "$CTX" upgrade --install prometheus "$CACHE/prometheus-$PROM_CHART_VERSION.tgz" \
  -n monitoring -f "$TRACKB/helm/prometheus.yaml" --wait --timeout 5m
k apply -f "$TRACKB/manifests/platform/monitoring-networkpolicy.yaml"
k -n monitoring get pods,svc
