# Track B: secured deployment (P5)

Online Boutique v0.9.0 on a k3d cluster with an Istio sidecar mesh, Prometheus, and an
OpenTelemetry collector that decides each span's sender from the TCP connection. The plan,
its review and the decisions are in the knowledge base: `Msc-project/09-results/p5/2026-11-29-trackb/probes/`
and the decisions log entry "P5 (Track B) plan". Design changes made while building are in
[`NOTES.md`](NOTES.md); every version is pinned in [`versions.lock`](versions.lock).

Everything runs on the **worker**. Sync the directory and run the scripts there:

```bash
rsync -a trackb/ worker:~/msc_project_phase_one/trackb/      # never --delete: terraform state lives there
ssh worker
cd ~/msc_project_phase_one/trackb
```

## Up and down

```bash
scripts/up.sh      # terraform apply: k3d cluster, then Istio + Prometheus + collector + OB (~4 min with images cached)
scripts/down.sh    # terraform destroy: deletes the k3d cluster
scripts/g1_t5_teardown_check.sh   # after down.sh: proves nothing is left (G1-T5)
```

`up.sh` first runs `scripts/00-tools.sh`, which fetches into `~/trackb-cache` the kubectl that
matches the cluster, the Istio 1.32.0 release tarball whose charts are used, and the Prometheus
chart. Both archives are sha256-checked against `versions.lock`.
The kube context is `k3d-trackb`; use `~/trackb-cache/bin/kubectl --context k3d-trackb`.

Terraform (`terraform/main.tf`) is one stack of two `terraform_data` resources with `local-exec`:
`cluster` runs `scripts/10-cluster-up.sh` (k3d from `k3d/cluster.yaml`) and deletes the cluster on
destroy; `platform` runs `scripts/20-platform.sh`, which calls `21-istio.sh`, `22-prometheus.sh`,
`23-collector.sh`, `24-test-image.sh` and `25-ob.sh` in order. Each step is idempotent and can be
re-run by hand. A change to any platform input re-runs the platform step on the next `up.sh`.

## What runs where

| Namespace | What | Notes |
|---|---|---|
| `istio-system` | istio-base, istio-cni, istiod 1.32.0 | sidecar mode, tracing off, Prometheus merge off, mesh mTLS STRICT |
| `ob` | Online Boutique v0.9.0 (`manifests/ob/`) | injected; PSS `restricted`; SDK tracing to the collector; port 4317 bypasses the sidecar |
| `observability` | OTel collector contrib 0.165.0 (`manifests/collector/`) | no sidecar; strip -> k8sattributes -> sender -> batch -> file; ingress 4317 from `ob` only |
| `monitoring` | Prometheus (chart 31.0.0) | 15 s scrape of Envoy :15020 and cAdvisor; no Pushgateway, alertmanager or admin API; no ingress from `ob` |

## Tests (each prints one JSON object with `"result": "pass"|"fail"`)

| Script | Checks |
|---|---|
| `scripts/g1_t3_policy.sh` | G1-T3: `outsider` cannot reach the collector :4317; `ob` can |
| `scripts/g1_t3b_monitoring.sh` | G1-T3b: `ob` cannot reach Prometheus :9090; no Pushgateway :9091; admin API off |
| `scripts/smoke_attribution.sh` | every OB span gets its own deployment as `provrca.sender` (`WINDOW=180`) |
| `scripts/strip_check.sh` | pre-set `k8s.*` / `provrca.*` resource attributes are replaced by the real sender's |
| `scripts/strip_check_negative_control.sh` | the same check fails when `transform/strip` is removed (then restores the collector) |
| `scripts/g1_t5_teardown_check.sh` | G1-T5, after `down.sh` |

`scripts/run_tests.sh` runs all of them except G1-T5 and saves the JSON under `out/tests-<ts>/`.
Outputs (captured OTLP files, image digests, pip freeze of the test image) go to `out/`, which git ignores.
