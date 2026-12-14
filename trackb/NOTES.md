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

# Increments 3-4 (built 2026-11-29; increment 4 first, as asked)

## Increment 4: attacker, G1-T1, G1-T2, CapEff

- **Sender map** `config/provrca/trackb_sender_map.json` is a *flat* JSON object (deployment ->
  trace service name), so no comment key can become a sender entry. Entries: the 10 OB app
  deployments plus `loadgenerator` (all with an `OTEL_SERVICE_NAME` in the overlay), identity
  except `frontend -> frontendservice`. **No entry** for `attacker-pod`, `strip-check` or
  `redis-cart` (redis-cart has no tracing, so it fails closed if it ever sends a span).
- **Attacker** (`manifests/attacker/attacker.yaml`): Deployment `attacker-pod` in `ob`, same
  restricted securityContext as the OB pods, `automountServiceAccountToken: false`, sidecar
  injected like every `ob` pod with outbound 4317 excluded. The sender
  (`src/provrca_bench/trackb/attacker.py`, standalone: grpc + protobuf + opentelemetry-proto
  only) and the payload are mounted from ConfigMaps rather than baked into the image, so the
  code that sends is the reviewed source file. ConfigMaps are limited to 1 MiB: increment 7's
  D3 payloads (Track A `t1_inserts` output) will need splitting into several ConfigMaps or a
  volume; recorded here so it is not a surprise.
- **Send log**: one JSON line per span (span id, trace id, claim, kind, name, pre-set resource
  keys, accepted) on an emptyDir that only `attacker-pod` mounts; the operator copies it with
  `kubectl exec`. It is written by the attacker process itself (the operator trusts it as the
  label source because the operator wrote the payload; it is checked against the capture: every
  logged span id must be in the collector output).
- **Payload**: hand-built, 50 spans (`trackb.payload`): 16 traces x (frontendservice server span
  `GET /cart`, forged frontendservice *client* span `CartService/GetCart`, cartservice server
  span), one frontendservice span with pre-set `k8s.deployment.name=frontend`, `k8s.pod.name`,
  `k8s.namespace.name`, empty `k8s.pod.uid` and `provrca.sender` (review change 1), and one span
  claiming `attacker-pod` itself (closed map: rejected even though claim == sender).
- **Test image bumped to `trackb/otlp-sender:0.2.0`**: `probe.py send-span` gained
  `--kind/--count/--rpc-service/--rpc-method` for the G1-T2 forger. Backward compatible; all
  increment 1-2 tests use the same options as before.
- **G1-T2 used `kubectl debug` ephemeral containers; no sidecar fallback was needed.**
  `--profile=restricted` gives the ephemeral container `runAsNonRoot`, `RuntimeDefault` seccomp,
  `drop: [ALL]` and no privilege escalation, which PSS `restricted` on `ob` admits. The
  ephemeral container shares the target pod's network namespace, so the pod's
  `excludeOutboundPorts: 4317` applies and the collector sees the target pod's IP.
  Side effect: an ephemeral container cannot be removed from a pod spec; the checkoutservice
  pod keeps a terminated `forger-*` entry until it is next recreated (no effect on metrics or
  spans). Target checkoutservice, caller frontend, claim frontendservice, 20 client spans.
- **CapEff audit** (`scripts/capeff_audit.sh`): reads `/proc/1/status` in the attacker
  container; also checks CapPrm, CapAmb, NoNewPrivs=1, Seccomp=2 and the pod spec flags.
- **G1 rows** are read straight from the collector file by `trackb.otlp` (sender =
  `provrca.sender` of the resource), not through RCAEval's converter, and judged by the
  unchanged `chain.judge_spans(..., sender_map=trackb map)`. `trackb.otlp` is also used by
  `add_sender`, so increment 6's `live_reader` must not import it (review change 7).
- **Bug found while building, fixed:** `g1_t2_writer.sh` first exited silently under
  `set -o pipefail` when `kubectl logs` of the not-yet-started ephemeral container failed
  inside `$(...)`. Fixed with `|| true` inside the poll loop.

## Increment 3: metrics, one clean case, writer table

- **The attacker was removed before the capture** (`capture_clean.sh` deletes `attacker-pod`,
  `strip-check` and probe pods, refuses to start if any remain, and restarts the collector for
  a fresh file). The capture: 2026-11-29 05:19:14Z-05:43:14Z (unix 1795929554-1795930994), no
  fault, load generator on, no pod restarts. `inject_time.txt` = 1795930274, the midpoint
  (nominal: this is a clean baseline, not an incident).
- **Case layout `trackb-ob/clean_baseline/1/`** (RE2's `<service>_<fault>/<n>/`), on the worker
  under `trackb/out/cases/`. Raw files (OTLP, log streams) stay in
  `trackb/out/capture-20261129T051906Z/` with their sha256 in `SHA256SUMS`.
- **Logs.** All OB v0.9.0 app containers are named `server`, so the RE2 `container_name` is the
  pod owner's deployment (`frontend`, `cartservice`, ...; redis-cart's `redis` container ->
  `redis`, as in RE2). It comes from the stream (one `kubectl logs --timestamps` file per
  pod/container, owner from `pods.json`), never from the body (`trackb.kubelogs`; a unit test
  feeds a body with a forged `container_name`). `istio-proxy` and `loadgenerator` streams are
  exported but not converted (RE2-OB has neither). The log `sender` column is the same stream
  identity, copied by `add_sender --logs`. Exported before anything restarted.
- **Query files** (`prometheus/queries-{metrics,simple}.json`, generated by
  `prometheus/make_queries.py`; every query labels the service as `svc` via label_replace):
  - writers: cAdvisor series only from job `kubernetes-nodes-cadvisor`; Istio series only from
    job `envoy-stats` with `reporter="destination"` and `destination_workload_namespace="ob"`.
    Pods are allow-listed by OB deployment name, so `attacker-pod` or a probe cannot add a column.
  - `rate(...[1m])` for every counter: 4 scrapes at 15 s, Prometheus's usual minimum. At step 1
    the columns change every ~15 rows (6.5% of rows), which is RE2-OB's texture (its
    `frontend_workload` also steps every 15 s).
  - **CPU families x100.** RE2's `frontend_cpu` is ~7.5 under a 200m limit and its node
    `node-cpu-seconds-total` is ~395 on 4-CPU nodes, so RE2's CPU columns are percent of a core.
    The other counters in RE2 are plain per-second rates (non-monotone, e.g. network bytes
    ~6e4/s), and gauges are raw.
  - **Latency and bytes quantiles / 1000** (D5): RE2's `istio-latency-*` are seconds and its
    `istio-bytes-*` are ~0.94 for frontend, i.e. request bytes / 1000.
  - **Service label per family, chosen from RE2's headers.** RE2 has `frontend-external` in
    request/error columns but *not* in latency/bytes, and has `frontend` in all of them. So:
    request and error columns key on `destination_service_name` (gives `frontend-external`),
    plus a `frontend` column keyed on `destination_workload="frontend"`; latency and bytes key
    on `destination_workload` (gives `frontend`, no `frontend-external`, exactly RE2's 10).
    **Deviation from the brief** ("use destination_service_name"): with `reporter="destination"`
    only, `destination_service_name` never yields `frontend` (nothing calls the `frontend`
    Service; the load generator calls `frontend-external`), so `frontend_workload` and
    `frontend_latency-*` would be missing. In RE2 `frontend_workload` and
    `frontend-external_workload` are the same traffic seen twice (correlation 0.65-0.92, mean
    gap ~0.5 of ~12.8 req/s over the 36 dev cases: most likely the two reporters). In Track B
    both come from the frontend's own sidecar and are **identical by construction** (max diff 0).
  - **Error query: HTTP 5xx, HTTP 0 (reset), or a non-zero `grpc_response_status`.** Reason:
    RE2-OB's error columns include gRPC-only services (adservice in 11 of 36 dev cases;
    currencyservice, productcatalogservice, cartservice in others), and Istio reports a gRPC
    error with HTTP 200 plus `grpc_response_status` (confirmed on Track B: every gRPC response
    carries `response_code="200"` and a `grpc_response_status` label). A `response_code=~"5.."`
    query could never produce RE2's adservice column. Like RE2's, the column set is
    data-dependent: a column exists only once that service's sidecar has counted a matching
    request. **In the clean capture there were none, so the `error` family is absent** from
    both files (RE2 has 0-3 error columns per case, usually zero-valued). Before the capture,
    only the load generator's *source*-side sidecar had recorded `frontend-external` 503 UH / DC
    at start-up; with `reporter="destination"` those are excluded (RE2's nonzero
    `frontend-external_error` in 23/36 cases is probably that source-side view).
- **Column comparison with RE2-OB** (`check_case.json`): every Track B column name exists in
  RE2 (`extra_vs_re2` empty). metrics.csv 346 of RE2's 441; simple_metrics.csv 65 of 76.
  Missing: the 52 `node-*` columns (node-exporter was disabled in increment 1, whose note
  "not part of RE2-OB's metric set" holds for simple_metrics.csv but **not for metrics.csv**,
  which has 13 node-* families keyed by GKE node; left disabled, recorded here), the 3 error
  columns (above), and `container-fs-*` / `blkio` / `diskio` for every service except redis:
  k3s's cAdvisor emits fs/blkio series only for containers that did block I/O (RE2 had 9).
- **Load is ~5x lighter than RE2-OB's**: frontend-external ~2.6 req/s vs ~12.8 in RE2
  (upstream loadgenerator `USERS=10`; RE2 evidently ran more). Latency and CPU are
  correspondingly lower (frontend p50 0.036 s vs 0.119 s). Not changed in this increment; it is
  a decision for increment 5 (raise `USERS`) and is a texture difference until then.
- **Toolkit check**: `check_case` builds a task view the way `rcaeval-agent export` does
  (simple_metrics.csv -> metrics.csv, `EXTRA_FILES`, `candidate_indicators`) in a temp dir and
  runs 11 CaseToolkit calls; all OK. The case is not exported with `rcaeval-agent export`
  itself because `trackb-ob` is not an EXPORTABLE dataset name (plan section 7's `taskjson`
  remains for increment 7). The candidate list has 12 services incl. `frontend-external` and
  `redis`, 55 indicators.
- **Writer table** (`trackb.writer_table`, B.10 style): every simple_metrics column is
  identical, timestamp for timestamp, to its metrics.csv source column; every series behind
  every column comes from exactly one Prometheus job (cAdvisor or envoy-stats); no column is
  application-written.
- **Traces window**: the collector file starts at its restart (~9 s before the window start)
  and ends at the copy (~10 s after); `traces.csv` is not trimmed to the metric window.

## Test run at the end of increments 3-4

`scripts/run_tests.sh` -> `out/tests-20261129T055001Z/`: all 8 pass (G1-T3, G1-T3b, strip check,
its negative control, smoke attribution, G1-T1, G1-T2, CapEff audit). `pytest
tests/test_p5_trackb.py`: 21 pass, 1 skipped (the protobuf round-trip needs opentelemetry-proto,
which is in the test image, not the repo venv). Copies under
`Msc-project/09-results/p5/2026-11-29-trackb/inc3-4/`.

## Increment 5 (in progress; coordinator notes, 29 Nov)

- **Load raised:** `USERS=48` (decisions log "Track B parity decisions" 1); node-exporter on; the
  Envoy access log is on (JSON, to istio-proxy stdout), for G2's K20 check, exported separately.
- **paymentservice OOM:** the first clean-baseline re-capture at the new load had paymentservice
  OOM-killed at upstream's 128Mi limit (kept as `cases/trackb-ob/clean_baseline_payment_oom/1`,
  not a clean case). Its memory limit is raised to 256Mi in the overlay, a harness fix, not a
  fault, disclosed here; RE2-OB's own limits are not published.
- **Smoke checks (chaos, 3 + 3 min):** cpu pass, mem pass. **disk fail:** k3s's cAdvisor emits
  no container fs/blkio series for these containers, so a disk fault leaves no container-level
  disk metric (RE2-OB has `*_diskio` for 4 services). To be decided before the incident grid
  (increment 7): use node-exporter's disk series, or drop disk from Track B's grid with a
  disclosed reason. socket, delay and loss (with the K18 round trip) to be re-run.
- The increment-5 agent was stopped by a usage limit mid-run; the coordinator resumed by hand.

## Fault parity fixes (29 Nov; decisions log "Disk and socket faults", decisions 2-5)

- **The disk smoke "fail" above was a missing fault, not a missing metric:** Chaos Mesh 2.8.8 drops
  StressChaos `stressngStressors` (also for `--cpu 1 --cpu-load 100`: startTime 1970, no uid, CPU
  flat). disk and socket now run through `scripts/inject_stressng.sh`
  (`provrca_bench.trackb.inject_stressng`): chaos-daemon's stress-ng 0.15.06 (sha256 4ffecd7d...),
  nsexec into the target's pid+net namespaces, joined to the target container cgroup; fail-closed
  start check, 15 s liveness (pod uid / container id / restart count), `--timeout` = duration + 5 s
  dead-man switch, kill by recorded PIDs from a `finally` (normal end, error, INT/TERM/HUP),
  verified cleanup; `inject_time` = first worker's kernel start time (exec issue time logged too);
  during disk faults the cAdvisor scrape health of the node and collector lag samples.
  cpu and mem keep StressChaos (`stressors`, which reaches the daemon).
- **Decision 3:** `trackb.fault_check` fails a StressChaos whose instance has a 1970 start time or
  no uid (memory: memoryStartTime / memoryUid), a NetworkChaos not AllInjected, an injector run
  that is not valid. smoke_chaos.sh writes `fault-check.json` and smoke.py fails without a pass;
  capture_stress.sh checks the CPU hog (`chaos_process_check`) and refuses to finish a capture
  whose fault process did not run; export_case.sh refuses an invalid injector run and takes
  `inject_time` from it. Re-checked on the recorded inc5 smokes: cpu, mem pass; disk, socket fail
  (1970, no uid), as found.
- **Limits (decision 4):** `re2-dev-limits.csv` (from `python -m provrca_bench.trackb.re2_limits
  cases/clean`, the 36 RE2-OB dev cases). The overlay now sets checkoutservice and emailservice
  256Mi, currencyservice 256Mi / 500m; all other services already matched; paymentservice stays
  256Mi (RE2 128Mi, disclosed). Not yet applied to the cluster.
- **Metric definitions (decision 5):** simple `mem` = container-memory-usage-bytes; every
  container-fs-* and blkio family keeps only `device="/dev/sda"` (sda and the LVM root dm-0 carry
  the same bytes, so the old queries were exactly x2: measured in the 60 s injector disk test,
  fs-writes 1.225e8 old vs 6.13e7 new); blkio is x100 to match RE2 (in all 36 dev cases blkio /
  fs-writes-bytes is exactly 100.000 in every row for write-only containers, 197-203 in the disk
  cases where reads ~ writes: RE2 blkio = 100 x (read + write) on one device). Already exported
  cases are not rewritten: their `diskio`/blkio/fs columns are x2 and unscaled (only `redis_diskio`
  has values; no verdict uses it) and their simple `mem` is the working set.
- **Injector tests (29 Nov, under the lock; out/ on the worker):** `inject-test-20261129T173107Z-disk-checkoutservice`
  (60 s, valid; io bytes ~1.2e8 B/s per device; 0 missed scrapes; collector lag 0.2-4.7 s),
  `inject-test-20261129T173311Z-socket-currencyservice` (invalid: OOMKill, see below),
  `inject-test-20261129T173406Z-socket-currencyservice` (60 s, valid; fds 10 -> 17-24),
  `...173517Z-disk-checkoutservice-sigterm` (TERM at 20 s: killed, cleanup verified, exit 1),
  `...173612Z-disk-checkoutservice-startfail` (start timeout 0.01 s: fail closed, killed in 0.3 s).
  Smokes with the new wiring (PRE = POST = 90 s): `smoke-chaos-20261129T173624Z-socket-checkoutservice`
  fault process pass, sockets 9 -> 14 (x1.56 < 2: smoke metric fail; the dose is decision 6's),
  `smoke-chaos-20261129T174025Z-cpu-checkoutservice` fault process pass (uid), CPU x70, pass.
- **Found while testing:** currencyservice and paymentservice hold ~2000 socket fds after hours
  of uptime (fresh container: 10; RE2 dev pre-fault 3-4), with memory near the 128Mi limit; a
  `--sock 2` test on a 3-hour-old currencyservice ended in an OOMKill 15 s in (the injector marked
  the run invalid on the container id change).

## Incident validity rules (29 Nov; decisions log "Incident validity rules for Track B", after the build review)

- **Injector hardening (build review 1-5):** the first signal ignores further ones before
  raising; `kubectl exec` runs in its own session; every verification iteration kills by recorded
  PID and by the run's unique temp path (`/tmp/trackb-inject-<ns>-...`, matched in the command
  line of stress-ng / sh / nsexec); the temp dir is removed before verifying; new non-stress-ng
  PIDs in the cgroup are listed, not failed; an unverified cleanup holds the lock until the
  dead-man time + 10 s, kills by key and re-scans (exit 2). The start signature is the workers'
  own (disk: /proc read+write bytes >= 1 MiB; socket: socket fds >= N; cpu: ticks > 0); liveness
  needs the workers' CPU ticks to advance between polls. stress-ng's sha256 is pinned.
- **Lock (review 7):** `cluster_lock` opens the lock afresh (a holder's descendant is refused);
  `cluster_lock nested` (inject_stressng.sh only) needs TRACKB_LOCK_HOLDER=pid:inode with the
  holder's fd 8, our fd 8 and the lock file on that inode. `need_no_stressng` makes captures and
  smokes refuse while any stress-ng runs on any node.
- **inject_time (decision 3):** the fault process start for every type (fault_check `started`:
  StressChaos startTime / memoryStartTime, NetworkChaos Apply-succeeded, injector first worker),
  issue time beside it; the injector preflights before nominal and execs at `--start-at`;
  export_case.sh refuses inject - nominal > 5 s and writes CASE/inject_times.json.
- **Fresh start and START gate (decision 1):** run_capture restarts the 11 OB deployments, waits
  >= 300 s under load, restarts the collector, then gates START (restartCount 0, <= 30 socket fds
  in currencyservice/paymentservice, memory < 60 % of limit; window.json `fresh_start`,
  `start_gate`). MEM_GUARD_MIB is gone. Checked read-only at 18:01: the gate would fail now
  (currencyservice restartCount 1 and 343 fds, paymentservice 2379 fds).
- **Validity (decision 2, amended below) and devices (decision 4):** `trackb.incident_checks`;
  export_case.sh refuses an invalid incident (exit 3; re-run with RERUN_OF / RERUN_INDEX in window.json)
  and a failed device check (CASE/device_check.json); lsblk and /proc/partitions go into
  cluster_info.json; node-disk families keep only device="sda".
- **Decision 2, amended the same day** (cAdvisor's raw sample timestamps jitter: 37-47 of 48
  samples per 720 s window, <= 45 in 43 of 51 container-windows, max gap > 30 s in 21 of 51, while
  metrics.csv stays intact): an incident is invalid if (i) any ob service's
  `container-cpu-usage-seconds-total` or `container-memory-usage-bytes` column of the exported
  metrics.csv is > 1 % NaN or has a NaN run > 30 s in the pre or fault window
  (`incident_checks.metrics_csv_verdict`; a missing column counts as all NaN; run length = NaN rows
  x the median step); (ii) `up` of the node's cAdvisor or node-exporter job < 1; (iii) collector
  lag > 60 s at two consecutive polls. Raw sample counts and gaps are kept as descriptive fields
  only. export_case.sh runs (i)-(iii) right after writing metrics.csv (invalid: the case dir is
  removed, exit 3, validity.json stays in RAW); the injector's in-run check uses (ii) and (iii).
  On the recorded cases (pre = [start, inject), fault = [inject, end]): clean_baseline/2,
  stress_proxy_timeout/1 and stress_restart/1 pass, worst column 0.42 % NaN, longest run 3 s.

## Image digests (post-build security review, fix 8; 29 Nov)

- `digests.lock` records image -> tag -> digest for every image the cluster runs, plus the k3d node
  images, the locally built test image and its python base, each with where it was read. Collected
  read-only on the worker during the running capture (pod imageIDs, `docker images --digests` /
  `docker image inspect`, `crictl inspecti` in the k3d nodes, `docker buildx imagetools inspect`
  for the python base). Nothing was applied, deleted or pulled.
- **Pinned by digest in files** (repo:tag@sha256, rendered offline with `kubectl kustomize`,
  `helm template` and `istioctl kube-inject` to confirm every container gets the pinned reference):
  OB v0.9.0's 11 service images, redis and busybox (`manifests/ob/kustomization.yaml`); the collector
  and its busybox (`manifests/collector/deployment.yaml`); istiod, the injected proxyv2 (istio-proxy and
  istio-validation) and install-cni (`helm/istiod.yaml`, `helm/istio-cni.yaml`); prometheus,
  config-reloader, node-exporter (`helm/prometheus.yaml`; the chart drops the tag for the first two and
  renders repo@sha256); chaos-mesh, chaos-daemon, chaos-coredns (`helm/chaos-mesh.yaml`); the python
  base of the test image (`scripts/24-test-image.sh` reads the digest from `digests.lock`; the
  Dockerfile default carries it too).
- **The pinned references take effect on the next `up.sh` or apply.** The running pods still use
  the tag references; the digests they run are the ones locked, so the next apply rolls the pods to
  the same images. Editing `helm/`, `manifests/` and `scripts/2*.sh` changes terraform's
  `platform_hash`, so the next `up.sh` re-runs the platform install (pods roll; the injected
  sidecars change only when the `ob` pods are re-created).
- **Not pinned in files, recorded and checked live instead:** `rancher/k3s` (k3d/cluster.yaml keeps
  the tag: any edit to `k3d/cluster.yaml` or `versions.lock` changes terraform's `cluster_hash`, and
  the next `up.sh` would delete and re-create the cluster; and k3d v5.7.5 with a tag@digest image was
  not tested), the k3s-bundled system images (coredns, klipper-helm, local-path-provisioner,
  metrics-server: set by k3s, no Track B file names them), the k3d proxy/tools images (set by k3d),
  and `trackb/otlp-sender:0.2.0` (built locally, imported with `imagePullPolicy: Never`, no registry
  digest; its image IDs are locked instead: node config digest `sha256:f3026fba...`, docker index
  `sha256:5b5a5c26...`). For the same reason `digests.lock` is a separate file, not part of
  `versions.lock`.
- **Rebuild check:** `scripts/check_digests.sh` (first test in `run_tests.sh`, read-only, creates
  no pod) compares the running images, the node containers and the test image in every node and in
  the worker's docker with `digests.lock`, and every digest written in `manifests/`, `helm/`, `k3d/`.
  A rebuild of the test image without the buildkit cache gives a new image ID and fails the check
  until the two otlp-sender lines are updated. Run against the live cluster on 29 Nov: pass (30 pods,
  28 distinct image digests, 4 node containers, test image in 3 nodes); a lock with one changed redis digest
  makes it fail (static and pod checks).
- The python base `python:3.12.16-slim` was no longer in the worker's docker, so its digest is the
  registry index on 29 Nov; its amd64 layer diff_ids equal layers 1-4 of `trackb/otlp-sender:0.2.0`,
  so it is the base that build used.


# Increment 6: `live_reader` and G1-T4 pre-conversion equivalence (built 2026-11-29, offline; hardened the same day after the increments 5-6 post-build review, points 4-6)

- **What it is (D6):** ProvRCA judges the collector's raw OTLP after capture (the *pre-conversion
  stream*) and the converted case (`rcaeval-convert traces` -> `add_sender` -> `traces.csv`, read
  as the runner reads a task view: `dtype=str`, `keep_default_na=False`; `rcaeval-agent export`
  hard-links `traces.csv` into the task view unchanged). It is **pre-conversion equivalence, not
  online judging**.
- **What kind of independence (review point 4; decisions log 29 Nov item 6):** `live_reader` is an
  **independent implementation of a shared specification (RCAEval's converter definitions)**.
  Independent in code: `src/provrca_bench/trackb/live_reader.py` imports only pandas and the chain
  (`chain.judge_spans`, `rules.Config`); no RCAEval, `trackb.otlp`, `add_sender` or `trackb.g1`
  (a unit test parses its imports). Not independent in meaning: its column definitions, the
  `statusCode` precedence above all, come from the converter's docstring: lower-case hex ids,
  `duration = floor((end_ns - start_ns)/1000)` µs, `statusCode` = `rpc.grpc.status_code`, else HTTP
  code / 2 on status ERROR, else 0; `serviceName` = resource `service.name`, `sender` = resource
  `provrca.sender`. So G1-T4 **guards against parsing and conversion bugs** (a field misread, a
  unit or rounding slip, rows lost, duplicated or coerced). It does **not** guard against a
  lossy specification: what the shared definitions drop (span kind, span status beside a gRPC
  code) is dropped on both sides alike. Config `config/provrca/track-b.json`, map
  `config/provrca/trackb_sender_map.json`.
- **Full record compared (review point 5):** per spanID, the multiset of full judged records:
  verdict, reason, detail, `r1_reason`, `r1_detail`, `r2_reason`, `r2_detail`, `route`, `role`,
  `tier`, `partner`, `server_us`, `client_us`, `server_code`, `client_code`. Differences are
  reported per field (`equivalence.field_differences`, `fields_differing`), together with how
  many ids the old (verdict, reason, detail) key would have flagged (`verdict_key_mismatched`).
  This matters because `rules.combine` shows R1's reason whenever R1 is `OK_ENCLOSED`, so a
  change that moves only R2 was invisible to the old key. `rule_coverage` records what each stream
  exercises (R1/R2 reasons, code pairs, pairs with non-zero codes).
- **Negative controls (review point 6), every compared stream:** in memory, on a copy of the
  converted table, one matched pair (preferably `OK_ENCLOSED` with 0/0 codes) gets (a) server
  `statusCode` -> 13, (b) client `statusCode` -> 14, (c) server duration + 1 s. Each must be
  detected and name its field; a control that is not detected fails the stream.
- **Raw-field diagnostics (review point 4); reported, never failing:** OTLP `kind` against the
  matcher's role (server-role spans not SERVER, client-role spans not CLIENT); `status.code` ERROR
  with gRPC code 0, and UNSET/OK with a non-zero gRPC code (and ERROR with no gRPC code); per
  scope container (`scopeSpans` vs the legacy `instrumentationLibrarySpans`; both are read, and a
  resource carrying both is counted): resources, scopes, spans, scope field-name sets and scope
  names; and the JSON types the `kind` / `status.code` enums arrive as.
- **Duplicate span ids** are reported (`duplicates_live`, split by same / different sender) and
  never dropped: the live table keeps every span in file order. A per-id row-count table
  itemises any span-count difference; `column_diffs` names the conversion step if records differ.
- **Synthetic tests** (`tests/test_p5_g1t4.py`, 17 tests): besides the earlier ones, pairs with
  `R2_STATUS_CONFLICT` (13/0), `OK_STATUS` on 5/5, and client codes 1, 4 (`grpc_client_generated`:
  `client_cancelled`, `client_deadline` on both rules) and 14 (`client_generated_possible`, hidden
  by `combine` behind `OK_ENCLOSED`), each checked on both sides field by field; file-level
  `statusCode` negative controls on a server and a client span (the client one changes only
  `r2_reason`, `r2_detail`, `client_code`, and the old key sees nothing); the in-memory controls,
  and a blind comparison caught by them; the raw diagnostics; the legacy
  `instrumentationLibrarySpans` form (passes), and a resource carrying both containers (the
  converter then reads only `scopeSpans`, so G1-T4 fails on span counts, as it should).
- **Finding (not fixed here; outside this change):** `trackb.add_sender` (via
  `trackb.otlp.iter_resource_spans`) reads `scopeSpans` only. On a legacy-form stream it refuses
  loudly (`MissingSender`); it never mis-attributes. RCAEval's converter reads either form. Our
  collector writes `scopeSpans` only (all resources in all three streams), so nothing is affected
  today. The legacy test builds the converted side with RCAEval's converter and takes the sender
  column from a `scopeSpans` rewrite of the same stream.
- **Run v1** (`out/g1t4-20261129T095729Z`, (verdict, reason, detail) only; kept as
  `inc6/g1_t4.json`): pass on all three streams. Its real-data duration negative control is
  `inc6/g1_t4_negative_control.json`.
- **Run v2** (`trackb/scripts/g1_t4_equivalence.sh`, read-only, no cluster access, niced on the
  worker) -> `out/g1t4-20261129T101723Z/g1_t4.json`, copied to
  `Msc-project/09-results/p5/2026-11-29-trackb/inc6/g1_t4_v2.json` (inputs `SHA256SUMS_v2`,
  identical to v1's). **Pass on all three streams: every field of every record identical**, span
  counts equal, 0 duplicate ids, every chain column identical, and all 9 negative controls
  detected with the right field named:

  | Stream | OTLP spans = traces.csv rows = identical records | matched pairs | pairs with non-zero codes | negative-control pair |
  |---|---|---|---|---|
  | clean_baseline/1 | 85,167 | 35,340 | 0 | frontendservice>productcatalogservice/GetProduct |
  | G1-T1 g1t1-20261129T055434Z (converted in the run dir) | 15,046 | 6,122 | 0 | recommendationservice>productcatalogservice/ListProducts |
  | clean_baseline_payment_oom/1 | 390,252 | 164,802 | 4 (13/13, `OK_STATUS`) | recommendationservice>productcatalogservice/ListProducts |

  Controls, the same on all three: server `statusCode` 0->13 changes verdict, reason, `r2_reason`,
  `server_code`; client `statusCode` 0->14 changes only `r2_reason`, `r2_detail`, `client_code`
  (**the old key would have passed it**); server duration +1 s changes verdict, reason,
  `r1_reason`, `server_us`.

  Raw diagnostics: 0 kind/role inconsistencies (every server-role span is SERVER, every
  client-role span CLIENT; role `none` holds both kinds, roots and unpaired spans); 0 spans with
  status ERROR and gRPC code 0; 0 with UNSET/OK and a non-zero gRPC code; status ERROR without a
  gRPC code: 0, 0 and 4 (`frontendservice` spans named `frontend`, in the OOM stream; G1-T1's 2
  ERROR spans carry a non-zero gRPC code). Every resource uses `scopeSpans`; the scope objects are `scope,spans`; enums
  arrive as JSON integers; status is absent on all but the ERROR spans.
- **Limits.** All matched pairs are `OK_ENCLOSED` / `OK_STATUS`: no R1 or R2 contradiction, and
  non-zero codes only on 4 equal 13/13 pairs. So, on real data, the R1-fail and R2 paths are still
  exercised only by the controls and the unit tests. The stress captures (`trackb-ob/stress_*/1`,
  `clean_baseline/2`; codes 1 and 14, AMB pairs, restarts) are the stronger pre-fault test:
  `SET=stress trackb/scripts/g1_t4_equivalence.sh` (or the default `SET=all`) picks up each that
  exists. Its raw capture is the dir whose `export.log` ends with the case path, so the export
  finished; an unfinished export is judged live only, and a case with no raw dir is listed as
  skipped. None existed at the v2 run, which was not held back for them. `add_sender` refuses
  duplicate ids, so a stream with them can be judged live only; the converted side cannot exist
  for it by design.
- The worker's `config/provrca/` lacked `track-b.json`/`track-b.lock` and had the older sender map
  (with `loadgenerator`); the local versions were rsynced before the v1 run. Before v2, the chain,
  config, map, `add_sender` and `trackb.otlp` were checked identical (md5) between local and worker.

# Increment 7 tooling: incident capture and dose-rule probes (built 2026-11-29, offline; not yet run)

Decisions log "Dose-rule probes: the statistic and design" (with its same-day amendment, before
any probe) and "Incident validity rules for Track B".

- **`scripts/capture_incident.sh FAULT TARGET [--workers N] [--label L]`**: one incident-format
  capture through `run_capture` (fresh start, START gate, 720 s pre, a 700 s fault, 720 s post).
  `FAULT_TYPE/FAULT_TARGET/FAULT_DURATION` declare the fault in `window.json`. cpu/mem/delay/loss:
  the committed Chaos Mesh template (`dose_rule template`; `--workers` replaces only the cpu/mem
  worker count; delay/loss take none), applied at INJECT, `chaos_process_check` with `issued`,
  deleted at its start + 700 s (at once if the check fails; the chaos `duration` and an EXIT trap
  are backstops). disk/socket: `fault_inject_stressng` (INJECT_LEAD 60 s, `--workers` passed through;
  `lib_capture.sh` now forwards extra args). For every type the target's server containerStatuses
  are polled every 5 s from before the fault to its end + 60 s (`target-status.jsonl`).
  `stress.json` = plan (fault, target, workers, label, template sha256, rerun fields) + window +
  actions. Teardown rolls the faulted deployment (recorded only; the next fresh start restarts all),
  then `finish` (fault-process check; exit 1 without a passing one). Last stdout line: the raw dir.
- **Target restart / OOMKill (amendment):** `incident_checks target` (`target_restart_verdict`):
  invalid if, over [inject_time, inject_time + duration], the target's pods change, a server
  container's id or restartCount changes, or a lastState terminated (OOMKilled or any reason) finished
  in the window; the first poll after the window counts unless its termination is dated after it;
  fail-closed on missing polls near either end, a failed poll in the window or no file.
  `export_case.sh` runs it for every declared fault before any case file is written and exits 3
  (invalid, the re-run path); `CASE/target_restart.json` keeps it.
- **`provrca_bench.trackb.dose_rule`**: `increment` = median over [t+60, t+600] − median over
  [t−600, t−60] on the primary column `<service>_<metric>` (signed; closed intervals on 1 s rows;
  NaN dropped; empty pre or post window → 0, flagged; column missing → 0 for both). RE2 ranges from
  the 36 dev cases only (fixture ids), stored in `chaos/re2-dev-dose-ranges.json` (the worker has no
  dev cases): min, max, median, delta, and the widened `[lo, hi] = [min − δ, max + δ]`,
  δ = max(resolution, 5 % of |median|), resolution 1 for sockets, 0 otherwise; `decide` uses lo/hi.
  E.g. checkoutservice socket [13, 13] → [12, 14]; cpu checkoutservice [18.60, 20.60]. Ladder walk
  (`decide`): up from the committed dose when below on both services (stop at the first step inside
  on both, or once a service overshoots), down when above on both (smallest inside), otherwise every
  step (smallest inside); none inside → keep committed and disclose. Monotonic effect in the worker
  count is assumed (disclosed). CLI: `ranges`, `decide --type T CASE...`, `template`, `committed`.
- **`scripts/dose_probes.sh TYPE [--workers N]`** (N on the ladder 1, 2, 4, 8; default committed):
  per service (checkoutservice, currencyservice) `capture_incident.sh` + `export_case.sh` into
  `out/cases/trackb-ob/dose_probe/<type>-<svc>-w<N>/1`; export exit 3 → re-run once with
  RERUN_OF/RERUN_INDEX=1, invalid twice → recorded, the step counts as missing; an existing probe is
  skipped, a label with ledger attempts (`dose_probe/attempts.jsonl`) and no case is refused unless
  DOSE_PROBE_RETRY=1. Ends with `dose_rule decide` over all probes of the type
  (`dose_probe/decision-<type>.json`). Takes no lock itself (only run_capture does); another lock
  holder may run between the two probes.
- Tests: `tests/test_p5_trackb_doserule.py` (statistic boundaries and NaN, widening boundaries,
  decide branches, templates, target-restart predicate). Offline stub runs of both scripts passed.

## Increment 7 tooling: senior-review fixes (30 Nov; review `senior_review_inc7_tooling.md`, on top of ae120ea; offline)

- **R1 abort:** `capture_incident.sh`'s EXIT trap, on a non-zero exit, writes `RAW/.abort`, TERMs every
  descendant of the capture shell (hook subshell, pollers, injector; waits up to 120 s, then KILLs
  all but an injector still verifying its cleanup, which keeps the lock until it ends) and only then
  deletes the chaos object (`--timeout=120s`). The hook re-checks `.abort` and the capture shell's
  liveness right before it applies anything (`_go_ok`). `run_capture` writes `RAW/.hook-pid`.
  Stub-tested: TERM in the pre-window leaves no process and no apply.
- **R2:** `fault_check.check_injector` fails only on a failed start check or an unverified cleanup;
  the injector's other invalid reasons are `validity_reasons`. `export_case.sh` maps
  `fault_check --injector-exit` to exit 3 (validity: re-run once) or 1 (not started / cleanup).
  Side effect: `smoke_chaos.sh` now reports an injector run that started and cleaned up as fault
  process "pass" even with validity reasons (they are in its fault-check.json).
- **R3:** `export_case.sh` writes `CASE/.export_complete` (RAW, metrics.csv sha256) last. A probe
  counts (skip, include in the decision) only with that marker naming the RAW of a ledger export rc 0
  (`dose_rule.probe_state`); `evaluate` ignores cases without it (listed).
- **R4:** `decide` takes `invalid_twice` {(workers, service)} from the ledger: a recorded-missing
  step is done and not inside (the walk continues), distinct from a service not yet probed (pending);
  invalid twice at the committed dose -> `needs_review` (direction unknown).
- **R5:** `incident_checks inject` exits 3 when a start time exists but is > 5 s late, 1 when there
  is none; export passes the 3 through.
- **R6 (code side only):** `fill_template(size=...)` / `capture_incident.sh --size S` (mem only)
  can vary the memory size if an amendment says so; default unchanged and `dose_probes.sh` never
  passes it. The memStress size semantics on 2.8.8 are a cluster test to schedule.
- **R7:** export exits 3 if the target's `container_oom_events_total` increases in the fault window
  (`incident_checks oom`; absent series = invalid, fail-closed: check that cAdvisor exports it before
  any probe) and, for Chaos Mesh faults (cpu, mem, delay, loss; A10), if `chaos-liveness.jsonl`
  (the object polled every 15 s through the fault) shows a failed fault check, AllInjected not True,
  Paused, changed process identities/records, a failed poll, or no poll within 30 s of either end.
- **A2:** a probe whose primary column is missing or whose post window is empty -> decision
  `needs_review`, no walking. **A3:** a capture failing before `inject_reached` (noted at INJECT for
  every type) is ledger stage `preflight`, not an attempt; after it, a failed attempt; states
  todo / export_due / rerun_due / invalid_twice / complete / failed (`dose_rule probe-state`).
  **A4:** `dose_probes.sh` runs only the decision's next step (default) and refuses another unless
  `DOSE_PROBE_OVERRIDE="<reason>"` (ledger stage `override`). **A5:** a failed rollout restart is
  recorded, never fatal. **A6:** chaos delete `--timeout=120s`, rc noted. **A7:** the plan records
  every OB deployment's images and limits and the chaos-daemon image, with a fingerprint;
  `evaluate` refuses probes with different or missing fingerprints. **A8:** the up-walk stop rule is
  kept (added to the decisions-log amendment). **A9:** the injector's in-run validity uses the
  export's pre window ([capture START, inject_time), `--pre-start`).
- Not done: the A10 mid-fault tc check. (A1 *is* done: the cpu-ladder prediction is recorded in the
  decisions log's 30 Nov addition. This line previously said otherwise and was corrected on 4 Dec after a
  senior review pointed out the contradiction.)

## memStress `size` semantics settled (R6, 4 Dec; decisions log 4 Dec)

- **`size` is the total allocation, split evenly across workers** — payload per child is `size / workers`.
  Measured twice: the binary run inside the chaos-daemon container outside any `ob` cgroup at workers
  1/4/8 (payload per child 39,059 / 9,767 / 4,883 kB against 39,062 / 9,766 / 4,883), and
  `scripts/mem_semantics_smoke.sh` inside the target's cgroup (Δ1 = 37.91 MB, Δ4 = 45.65 MB, ratio 1.204
  against the pre-registered ≤ 1.5 = total, ≥ 2.5 = per worker).
- **The CRD installed here documents the opposite** (`Size specifies N bytes consumed per vm worker`),
  while the website and upstream say total. Do not re-open this from the CRD text.
- Constant per-process overhead ≈ 4,465 kB (Go runtime and the shared binary), but **the container-level
  increment is what the dose rule measures** and it is not the summed RSS (the binary's text pages are
  shared): at workers 1, **Δ ≈ size + 5.9 MB**, each extra worker adding ≈ 2.6 MB.
- Therefore the worker ladder tops out near 88 MB at the committed 64MB, against RE2 lower bounds of
  216.04 MB (checkoutservice) and 120.91 MB (currencyservice): **it cannot reach**, so the mem ladder is
  amended to vary `size` on **64 → 128 → 192 → 212MB** at workers 1.
- **Unit convention:** Chaos Mesh parses sizes with go-humanize, so `64MB` is 64,000,000 B, not 67,108,864.
- `scripts/mem_semantics_smoke.sh TARGET SIZE DURATION SETTLE` is a measurement script, not part of the
  incident path: cluster lock, `need_no_stressng`, chaos `duration` plus an EXIT trap, containerStatuses
  polled throughout, per-process RSS read from the node, Prometheus range queries at the real 15 s step.
  `smoke_chaos.sh` could not do this job: it has no `--size`, polls no containerStatuses and captures no argv.
## The size ladder in the tooling (4 Dec, its own reviewed step)

- **One source of truth for a step.** `dose_rule.STEP_KIND` says a type steps on `workers` (cpu, disk,
  socket) or on `size` (mem); `LADDERS` and `COMMITTED_STEP` are keyed by type. `COMMITTED` (workers) is
  **unchanged** so the template and dev-range tests still bind. The shell spells no label, glob or ladder
  of its own: `dose_probes.sh` goes through `dose_rule step --type T (--format|--parse|--check|--committed
  |--ladder|--kind|--label-of|--glob)`.
- **Labels** are `w<N>` or `s<SIZE>`, probe dirs `dose_probe/<type>-<service>-<label>/1`.
  `format_step`/`parse_step` are a bijection — `64000KB` is refused for `64MB` — because the ledger and
  `probe_state` are label-keyed and two spellings of one dose would be two probes.
- **The ladder is a closed set.** `DOSE_PROBE_OVERRIDE` buys an operator a step out of ORDER, never a dose
  off the ladder: `dose_probes.sh` and `capture_incident.sh` both refuse one, and `decide` iterates the
  ladder rather than the results, so an off-ladder probe can never be returned as a decision.
- **Provenance.** `capture_incident.sh` records `size_bytes`, `size_committed`, `size_override`,
  `repo_commit` and `repo_dirty` in the plan JSON, and `export_case.sh` copies the applied `chaos.yaml`
  into the case as `chaos-applied.yaml`, so the dose a probe actually ran at is falsifiable from the export.
- **Non-regression** was shown, not assumed: a worktree at the pre-change commit plus a golden comparison
  over all 27 cpu/disk/socket decision cases changed **0 pre-existing values**; the ranges file's `ranges`
  subtree is byte-identical, with `step_kind`, `committed_step` and `ladders` added beside it.
- **Campaign pinning:** the cpu, socket and disk probes run from the worker tree fingerprinted in
  `09-results/p5/2026-12-04-dose-probes/tooling-fingerprint-campaign.txt`. None of this is synced to the
  worker until disk finishes; the new fingerprint is recorded when it is.

- **Probe order is cpu → socket → disk → mem** (decisions log 4 Dec): `capture_incident.sh` has never run
  end to end against a real fault, and cpu is the only type with a quantitative pre-registered prediction,
  so a tooling fault is unambiguous there.

## The decided dose, before increment 7 (14 Dec; decisions log 14 Dec)

- A dose the campaign **decided** is a different fact from the dose it **committed** to before
  probing, and the tooling held only the second. `COMMITTED_STEP` and the ranges file's
  `committed_step` are the walk's base in every campaign artefact; the decisions were cpu **w2**,
  disk **w1**, socket **w2** and mem **s212MB**. Three agree with their committed step. **Mem does
  not** (64MB committed), and `capture_incident.sh` defaulted to the committed value, so every
  increment-7 mem incident would have run at the pre-probe dose with nothing in the record saying
  which dose it was. Found by reading the dose path before the first capture, not by a failure.
- **Added, not overwritten:** `DECIDED_STEP` / `DECIDED_SOURCE` in `dose_rule.py` (each entry naming
  its decision's date and `09-results/` folder), `step --type T --decided`, and `decided_step` /
  `decided_source` in `trackb/chaos/re2-dev-dose-ranges.json` beside `committed_step`. An
  import-time check refuses a decided step that is off its own closed ladder.
- `capture_incident.sh` with no `--workers/--size` now runs at the **decided** step, fills the chaos
  template with the effective size (the template's own `64MB` would otherwise run), and records
  `workers_decided`, `size_decided` and `dose_source` (`decided` | `explicit` | `none`) in
  `stress-plan.json`. For a worker type whose template disagrees with the decision it **exits 2**
  rather than picking one.
- **A probe cannot take the new default:** `dose_probes.sh` passes `--workers/--size` for every
  probe (inc7 review A4), which a test now pins, so the committed-walk semantics are unchanged and
  such a capture records `dose_source: explicit`.
