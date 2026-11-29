# Track B build notes: deviations and findings (increments 1-2)

Changes from the plan (`plan_for_review.md`) and the senior review, with reasons. Built 2026-11-29.

## Versions (decision D1)

- **Istio 1.32.0, not the newest version in the helm repo.** The classic helm repo
  (`istio-release.storage.googleapis.com/charts`) has not been regenerated since 2026-11-06. It
  tops out at 1.30.8 and 1.31.0-rc.0, so `helm search repo` would have chosen 1.30.8, whose
  support ends on 16 Dec 2026. Istio 1.32.0 (GitHub release, 9 Nov 2026) is the newest release.
  Its charts are installed from the official release tarball, pinned by sha256 in
  `versions.lock`, and its images are the official `docker.io/istio/*:1.32.0`. The OCI chart
  locations I tried either did not have it or needed authentication.
- **k3s v1.37.2+k3s1**: the k3s `stable` channel, and Kubernetes 1.37 is on Istio 1.32's
  supported list. k3d v5.7.5 runs it without problems once the image is set explicitly.
- **kubectl v1.37.2** is downloaded to `~/trackb-cache/bin`. The worker's own v1.31.3 is outside
  kubectl's ±1 minor-version skew policy for this cluster.
- **Pinned floating upstream images.** OB v0.9.0 uses `redis:alpine` and `busybox:latest`. The
  overlay pins `redis:7.2.3-alpine` (what `redis:alpine` was when v0.9.0 was released) and
  `busybox:1.37.0`.

## Istio on k3d

- **istio-cni uses `global.platform=k3s`, not `k3d`.** Istio 1.32's k3d profile installs the CNI
  plugin into `/bin`. k3s 1.37's containerd looks in `/var/lib/rancher/k3s/data/cni`, so every
  pod sandbox failed with `failed to find plugin "istio-cni" in path [/var/lib/rancher/k3s/data/cni]`.
  The k3s profile has the correct bin dir, and k3d nodes are k3s containers.
- **PSS `restricted` works on `ob` as the review asked; no fallback to baseline was needed.**
  With istio-cni, pods get `istio-validation` and a native-sidecar `istio-proxy`, both
  dropping ALL capabilities, instead of the NET_ADMIN/NET_RAW `istio-init`.
  - `global.proxy.seccompProfile=RuntimeDefault` and a pod-level `seccompProfile` (the overlay)
    supply what upstream v0.9.0 lacks.
  - `observability` and `monitoring` also enforce `restricted`.
- **Mesh mTLS STRICT** is mesh-wide (`istio-system/default` PeerAuthentication). The load
  generator reaches the frontend through `frontend-external`, as the review asked.

- **ServiceLB is disabled** (`--disable=servicelb`). klipper-lb's svclb pods crash-looped with
  `can't initialize iptables table 'filter'` (legacy iptables): the host kernel has no legacy
  iptables modules. kube-router's NetworkPolicy enforcement is not affected (G1-T3 and G1-T3b
  pass). `frontend-external` keeps its ClusterIP, which is what the load generator uses, and
  its external IP stays `<pending>`.

## Collector

- **Required change 1 is implemented as specified:**
  `transform/strip: delete_matching_keys(resource.attributes, "^(k8s\\.|provrca\\.)")`, then
  `k8s_attributes` (connection only), then `transform/sender`, then `batch`, then `file`.
  The processor is named `k8s_attributes` because `k8sattributes` logs a deprecation warning in
  0.165.0. They are the same component.
- **Empirical confirmation of the review's source reading.**
  `scripts/strip_check_negative_control.sh` runs the collector without `transform/strip`. The
  forged `k8s.deployment.name=frontend`, `k8s.pod.name=x` and `k8s.namespace.name=y` all survive
  and `provrca.sender` becomes `frontend`. Only the empty `k8s.pod.uid` was overwritten.
  With the strip, all of them are the real pod's.
- **A bare Pod (no Deployment) gets `provrca.sender=UNATTRIBUTED`.** This was observed in the
  G1-T3 positive-control span. It is the path that required change 2 (a closed sender map)
  must reject, and it is in scope for increment 4.
- **OTLP/HTTP (4318) is not enabled.** The collector Service exposes 4317 and 8888 (its own
  metrics, scraped by Prometheus for `otelcol_receiver_refused_spans`). A namespace-wide
  default-deny plus `collector-ingress` admits 4317 only from `ob` and 8888 only from `monitoring`.
- **The `filereader` busybox sidecar** from the spike is kept, mounting the volume read-only.

## Prometheus

- **The chart's scrape jobs are a map in chart 31.x** (`scrapeConfigs`), not
  `serverFiles.prometheus.yml.scrape_configs`. Setting the latter appended a second
  `prometheus` job and crashed the server.
  - The annotation-driven jobs (pods, service endpoints, services) and the pushgateway job are
    disabled, so a workload cannot get itself scraped.
  - The jobs kept or added are: `prometheus`, `kubernetes-nodes-cadvisor` (the chart's: kubelet
    `:10250/metrics/cadvisor`), `envoy-stats` (each istio-proxy at `<podIP>:15020/stats/prometheus`)
    and `otel-collector`.
- **Disabled:** Pushgateway, alertmanager, kube-state-metrics and node-exporter. The last two
  are not part of RE2-OB's metric set.
- **The admin API stays off.** The chart only enables it through `server.extraFlags`, and
  G1-T3b checks it: the snapshot endpoint returns "admin APIs disabled".
- **The plan's "TSDB snapshot through the admin API" is therefore dropped,** following review
  change 4. Increment 3 exports with range queries (`rcaeval-convert metrics`) instead.
- **NetworkPolicy semantics.** "Deny `ob` → `monitoring`" is written as an allow-list:
  `namespaceSelector` with `kubernetes.io/metadata.name NotIn [ob]`. A probe from `outsider` is
  the positive control. As the review notes, kube-router still lets the local node reach
  pods, so host-network senders are out of this policy's reach. That belongs in the threat
  model, and change 2 covers it.

## Scope notes

- **"Spans from every OB service" means the 7 services that emit spans in v0.9.0,** the same 7
  as the G0 spike and RE2-OB's traces: frontend, checkout, currency, email, payment,
  productcatalog and recommendation. cartservice, shippingservice, adservice, redis and the
  load generator emit none.
- **The strip check runs from a one-off Deployment `strip-check`, not a bare Pod.** A bare Pod
  has no deployment to attribute.
- **NetworkPolicy is enforced by k3s's embedded kube-router.** Blocked connections are
  actively refused (`ECONNREFUSED`), not silently dropped. G1-T3 is re-run after Istio is up,
  as the review asked; the platform order guarantees this.
- **G1-T5 scope.** Teardown removes the cluster, its containers, volumes, network, kubeconfig
  context and terraform state. Cached images (`rancher/k3s`, the test image) and `~/trackb-cache`
  are kept deliberately; they are not cluster state.
