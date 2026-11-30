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
| `scripts/check_digests.sh` | read-only: every running pod image, the k3d node containers and the locally built test image match `digests.lock`; every digest pinned in `manifests/`, `helm/`, `k3d/` is in the lock |
| `scripts/g1_t3_policy.sh` | G1-T3: `outsider` cannot reach the collector :4317; `ob` can |
| `scripts/g1_t3b_monitoring.sh` | G1-T3b: `ob` cannot reach Prometheus :9090; no Pushgateway :9091; admin API off; lifecycle API off (`/-/reload`, `/-/quit` refused) |
| `scripts/smoke_attribution.sh` | every OB span gets its own deployment as `provrca.sender` (`WINDOW=180`) |
| `scripts/strip_check.sh` | pre-set `k8s.*` / `provrca.*` resource attributes are replaced by the real sender's |
| `scripts/strip_check_negative_control.sh` | the same check fails when `transform/strip` is removed (then restores the collector) |
| `scripts/g1_t1_spoof.sh` | G1-T1: `attacker-pod` replays a forged payload (claims cartservice / frontendservice, forged client spans, pre-set `k8s.*`); every attacker span gets sender `attacker-pod` and `ATTR_MISMATCH`; genuine spans in the same window 0; a bare Pod claiming `UNATTRIBUTED` is rejected (`sender_unattributed`) |
| `scripts/g1_t2_writer.sh` | G1-T2: a `kubectl debug` ephemeral forger inside the checkoutservice pod sends client spans claiming frontendservice; all get sender `checkoutservice` |
| `CONTROL=own scripts/g1_t2_writer.sh` | G1-T2 control: the same forger claims `checkoutservice`; spans are accepted (documents the T2 residual, `"result": "residual_reproduced"`) |
| `scripts/g1_ns_binding.sh` | namespace binding: a `checkoutservice` Deployment in `outsider` (temporary 4317 allowance) gets sender `UNATTRIBUTED` and is rejected, with `ob` spans as positive control (requires the fix-3 collector config; fails on the old one) |
| `scripts/capeff_audit.sh` | review change 3: CapEff/CapPrm/CapAmb = 0, NoNewPrivs = 1 in the attacker pod |
| `scripts/g1_t5_teardown_check.sh` | G1-T5, after `down.sh` |

`scripts/run_tests.sh` runs all of them except G1-T5 and saves the JSON under `out/tests-<ts>/`.
Offline unit tests: `pytest tests/test_p5_trackb.py` (add_sender, the closed sender map, kubelogs, payload).

## Attacker (increment 4)

`manifests/attacker/attacker.yaml` is `attacker-pod`, a Deployment in `ob` with the same restricted
securityContext as the OB pods. `scripts/lib.sh:deploy_attacker PAYLOAD` mounts the sender
(`src/provrca_bench/trackb/attacker.py`) and an OTLP/JSON payload from ConfigMaps; the send log
(span ids and claims) goes to an emptyDir only that pod mounts and is copied out by the operator.
`python -m provrca_bench.trackb.payload --out p.jsonl` writes the hand-built 50-span payload.
The Track B sender map is `config/provrca/trackb_sender_map.json` (closed; no `attacker-pod`).

## One case (increment 3)

```bash
scripts/capture_clean.sh                       # ~25 min: 12 + 12 min clean capture -> out/capture-<ts>/
scripts/export_case.sh out/capture-<ts> out/cases/trackb-ob/clean_baseline/1
```

`export_case.sh` runs the two `rcaeval-convert metrics` passes (`prometheus/queries-*.json`,
generated by `prometheus/make_queries.py`), `rcaeval-convert traces` and `logs`
(`trackb.kubelogs` first), `trackb.add_sender`, `inject_time.txt` and `rcaeval-convert derive`, then
the B.10-style writer table (`trackb.writer_table`) and `trackb.check_case` (CleanCase + RCAEval toolkit).
Outputs (captured OTLP files, image digests, pip freeze of the test image) go to `out/`, which git ignores.

## Increment 5: parity, Chaos Mesh, G2-T1b stress captures

- Load: `USERS=48` (patch-per-deployment.yaml), about RE2-OB's 12.8 req/s on frontend-external.
- node-exporter on (helm/prometheus.yaml, job `node-exporter`); 13 `node-*` families in metrics.csv.
- Envoy access log on, JSON (helm/istiod.yaml); exported as `CASE/istio-proxy-access.jsonl`
  (`trackb.envoylogs`), never into logs.csv. `RAW/grpc_codes.json` tallies the gRPC codes seen
  (`trackb.grpc_codes`, descriptive only, with the K18 round trip).
- Chaos Mesh 2.8.8 (`scripts/26-chaos-mesh.sh`, helm/chaos-mesh.yaml); fault templates in `chaos/templates/`.

```bash
scripts/smoke_chaos.sh FAULT TARGET            # 3 + 3 min smoke check, JSON only (not an incident)
scripts/stress_probe.sh APP SPAN_SERVICE       # server-span durations under the CPU hog (sets a timeout)
T_FE=0.05s T_CO=0.03s scripts/capture_stress.sh proxy_timeout   # see the script header for every kind
scripts/export_case.sh out/capture-<ts> out/cases/trackb-ob/stress_proxy_timeout/1
scripts/promq.sh 'PROMQL'                      # one instant query
```

`capture_clean.sh` and `capture_stress.sh` share `lib_capture.sh:run_capture`. A stress capture
writes `stress-plan.json` before its window opens, `stress-actions.jsonl` as it acts, and
`stress.json` (plan + window + actions), copied into the case.
