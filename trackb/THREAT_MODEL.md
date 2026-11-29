# Track B threat model (post-build security review, fix 4; 29 Nov 2026)

**What Track B shows:** in one secured deployment, a pod cannot get telemetry accepted under another deployment's identity. The sender attribute is assigned by the collector from the connection, never taken from the client. **Sender map** (`config/provrca/trackb_sender_map.json`, closed, no `attacker-pod`): cartservice, shippingservice and adservice stay in the sender map because they emit logs, whose attribution uses the same map; loadgenerator was removed because it emits neither spans nor converted logs.

**What it does not show:** it does not authenticate Track A's historical data, which remains assumed provenance with a simulated sender.

## Attacker (T1, the spoofer)

- **Position.** A workload in namespace `ob`: the `attacker-pod` Deployment.
- **No API rights.**
  - No API service-account token is mounted (`automountServiceAccountToken: false` on every `ob` pod). The only projected token is Istio's `istio-token` (audience `istio-ca`, which the API server rejects), mounted only in the `istio-proxy` sidecar, never in the app or `attacker` container.
  - No RoleBinding or ClusterRoleBinding names an `ob` service account, as a ServiceAccount, as the User `system:serviceaccount:ob:*` or through the group `system:serviceaccounts:ob`. The only bindings that reach them are the five Kubernetes bootstrap defaults for every authenticated user or service account (`system:basic-user`, `system:discovery`, `system:public-info-viewer`, `system:service-account-issuer-discovery`, `system:cluster-trust-bundle-discovery`), which allow API discovery, self-review and reading cluster trust bundles only.
  - The attacker therefore cannot create pods, exec into pods, attach ephemeral containers, or name a Deployment after a real service.
- **No capabilities.**
  - CapEff, CapPrm, CapInh, CapBnd and CapAmb are all 0; `NoNewPrivs=1`; seccomp RuntimeDefault.
  - It cannot open raw sockets (no NET_RAW), so it cannot spoof IPs or ARP-poison the bridge.
  - Pod Security `restricted` is enforced in `ob`, which istio-cni makes possible.
- **Network.**
  - It can reach the collector's OTLP port, as every `ob` pod must.
  - It cannot reach Prometheus or the Pushgateway (NetworkPolicy; G1-T3b).
- **Evidence:** `capeff_audit` and G1-T1. `capeff_audit.sh --rbac-only` (fix 9; read-only, `get` and `auth can-i` only) checks: (1) every RoleBinding and ClusterRoleBinding and its subjects, failing on any that reaches an `ob` service account other than the five bootstrap defaults above; (2) `kubectl auth can-i --list --as=system:serviceaccount:ob:SA -n ob`, failing on create, patch, update or exec on pods, pods/exec, pods/attach, pods/ephemeralcontainers or deployments, plus 11 explicit `auth can-i` probes that must all answer `no`, for every SA an `ob` Deployment uses, the attacker manifest's SA, `default` and every SA in `ob`; (3) the token check above on every `ob` pod. Without `--rbac-only` it also runs the capability checks on the attacker pod.
  - **Result (29 Nov 2026, live cluster, attacker not deployed): pass.** `ob` has one service account, `default`, used by all 12 Deployments and by the attacker manifest. Of 89 bindings, only the five bootstrap defaults reach it; `can-i --list` shows no pod, exec, ephemeral-container or deployment rights; all 11 probes answer `no`; all 12 `ob` pods have automount off and only the sidecar's `istio-ca` token. Output: `09-results/p5/2026-11-29-trackb/inc3-4/g1/capeff_rbac_audit.json`. The capability part was not re-run (it needs the attacker deployed).

## The genuine emitter (T2)

- A compromised **genuine** service (for example checkoutservice) sends spans from its own pod.
- They carry **its own** deployment as sender, so claims about another service are rejected (`claim_not_sender`; G1-T2).
- **Its lies about its own spans are accepted** by attribution. This is the T2 residual, which the rules R1/R2 address.
- G1-T2's control, the in-pod forger claiming its own service, is queued as fix 2.

## Out of scope, and residuals

- **Node and host-network traffic.**
  - kube-router lets the local node reach its pods.
  - A host-network sender's spans are associated with no pod and get sender `UNATTRIBUTED`, which attribution rejects (`sender_unattributed`).
  - Root on a node (T4) is out of scope.
- **IP reuse.**
  - `k8s_attributes` keeps deleted pods in its cache for a short time.
  - A new pod that receives a dead pod's IP inside that window could briefly be attributed to the dead pod's deployment.
  - An attacker cannot choose its IP. Chaos-driven restarts make this plausible during G2's restart capture, so that capture is read with this in mind.
- **The collector, Prometheus and the sidecars themselves** are trusted (T3/T4 out of scope).
- **Namespace binding** of the sender is queued as fix 3. Until then, a same-named Deployment in another namespace is stopped only by the NetworkPolicy on port 4317.
