# Track B threat model (post-build security review, fix 4; 29 Nov 2026)

**What Track B shows:** in one secured deployment, a pod cannot get telemetry accepted under another deployment's identity. The sender attribute is assigned by the collector from the connection, never taken from the client. **What it does not show:** it does not authenticate Track A's historical data, which remains assumed provenance with a simulated sender.

## Attacker (T1, the spoofer)

- **Position.** A workload in namespace `ob`: the `attacker-pod` Deployment.
- **No API rights.**
  - No service-account token is mounted (`automountServiceAccountToken: false` on every `ob` pod).
  - No RoleBinding or ClusterRoleBinding grants `ob` service accounts anything.
  - The attacker therefore cannot create pods, exec into pods, attach ephemeral containers, or name a Deployment after a real service.
- **No capabilities.**
  - CapEff, CapPrm, CapInh, CapBnd and CapAmb are all 0; `NoNewPrivs=1`; seccomp RuntimeDefault.
  - It cannot open raw sockets (no NET_RAW), so it cannot spoof IPs or ARP-poison the bridge.
  - Pod Security `restricted` is enforced in `ob`, which istio-cni makes possible.
- **Network.**
  - It can reach the collector's OTLP port, as every `ob` pod must.
  - It cannot reach Prometheus or the Pushgateway (NetworkPolicy; G1-T3b).
- **Evidence:** `capeff_audit` and G1-T1. The RBAC and token checks are to be added to `capeff_audit.sh` (fix 4).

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
