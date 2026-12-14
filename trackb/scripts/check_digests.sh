#!/usr/bin/env bash
# Image digest check (post-build security review, fix 8). Read-only: kubectl get, docker inspect and
# `crictl inspecti` inside the k3d node containers; nothing is applied, pulled or deleted.
#   * static: every sha256 digest written into manifests/, helm/, k3d/ and the test-image Dockerfile
#     is in digests.lock, and every `repo:tag@sha256:...` reference there agrees with the lock;
#   * cluster: every container of every pod (init, regular, ephemeral) runs an image listed in
#     digests.lock (WHERE cluster / k3d-node-image), and its imageID equals the locked digest;
#   * node-container: the k3d node and load-balancer containers run the locked image IDs;
#   * k3d-node-image / docker-host: the locally built test image (no registry digest) has the
#     locked image ID inside every k3d node and in the worker's docker (the rebuild check).
# Prints one JSON object; exit 0 on pass, 1 on fail. DIGESTS_LOCK overrides the lock file.
. "$(dirname "$0")/lib.sh"
need_cluster
LOCK=${DIGESTS_LOCK:-$TRACKB/digests.lock}
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT

k get pods -A -o json > "$W/pods.json"

# node containers: name, configured image, image ID
docker ps -a --filter "label=k3d.cluster=$CLUSTER" --format '{{.Names}}' | sort | while read -r c; do
  docker inspect --format "$c {{.Config.Image}} {{.Image}}" "$c"
done > "$W/nodes.txt"

# the test image inside each k3d node (server/agent): containerd image ID, or "missing"
for c in $(docker ps --filter "label=k3d.cluster=$CLUSTER" --filter "label=k3d.role" --format '{{.Names}} {{.Label "k3d.role"}}' \
           | awk '$2=="server" || $2=="agent" {print $1}' | sort); do
  id=$(docker exec "$c" crictl inspecti -o go-template --template '{{.status.id}}' "docker.io/$SENDER_IMAGE" 2>/dev/null || true)
  echo "$c ${id:-missing}"
done > "$W/node_images.txt"

# the test image in the worker's docker: index digest (containerd store) or image ID
docker image inspect --format '{{if .Descriptor}}{{.Descriptor.Digest}}{{else}}{{.Id}}{{end}}' "$SENDER_IMAGE" \
  > "$W/host_image.txt" 2>/dev/null || echo missing > "$W/host_image.txt"

python3 - "$LOCK" "$W" "$TRACKB" "$SENDER_IMAGE" <<'PY'
import glob, json, os, re, sys
lock_path, w, trackb, sender = sys.argv[1:5]

def norm(ref):
    """repo[:tag][@digest] -> (fully qualified repo, tag or None, digest or None)"""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) == 1 or not ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = ["docker.io"] + parts
    if parts[0] == "docker.io" and len(parts) == 2:
        parts = ["docker.io", "library", parts[1]]
    return "/".join(parts), tag, digest

lock = []   # (repo, tag, digest, where)
for line in open(lock_path):
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    f = line.split()
    lock.append((f[0], f[1], f[2], f[3]))
lock_digests = {d for _, _, d, _ in lock}

def lookup(repo, tag, wheres):
    return [(t, d) for r, t, d, wh in lock if r == repo and wh in wheres and (tag is None or t == tag)]

# ---- static: digests written into the platform files -------------------------------------------
files = sorted(set(
    glob.glob(f"{trackb}/manifests/**/*.yaml", recursive=True) + glob.glob(f"{trackb}/helm/*.yaml")
    + glob.glob(f"{trackb}/k3d/*.yaml") + [f"{trackb}/images/otlp-sender/Dockerfile"]))
static_bad, static_refs = [], 0
for fn in files:
    rel = os.path.relpath(fn, trackb)
    for n, line in enumerate(open(fn), 1):
        for d in re.findall(r"sha256:[0-9a-f]{64}", line):
            static_refs += 1
            if d not in lock_digests:
                static_bad.append({"file": rel, "line": n, "digest": d, "problem": "digest not in digests.lock"})
        for m in re.finditer(r"([\w.\-/]+:[\w.\-]+)@(sha256:[0-9a-f]{64})", line):
            repo, tag, _ = norm(m.group(1))
            locked = [d for t, d in lookup(repo, tag, {"cluster", "reference", "node-container"})]
            if m.group(2) not in locked:
                static_bad.append({"file": rel, "line": n, "ref": m.group(0),
                                   "problem": f"lock has {locked or 'no entry'} for {repo}:{tag}"})

# ---- cluster: every pod container ---------------------------------------------------------------
pods = json.load(open(f"{w}/pods.json"))["items"]
seen, bad, not_started = {}, [], []
containers = verified = 0

def by_digest(digest, wheres):
    """the lock rows that pin this exact digest (K52): identity by content, not by name"""
    return [(r, t) for r, t, d, wh in lock if d == digest and wh in wheres]

for p in pods:
    ns, name = p["metadata"]["namespace"], p["metadata"]["name"]
    st = p.get("status", {})
    for s in st.get("initContainerStatuses", []) + st.get("containerStatuses", []) + st.get("ephemeralContainerStatuses", []):
        containers += 1
        iid = s.get("imageID", "")
        m = re.search(r"sha256:[0-9a-f]{64}", iid)
        running = m.group(0) if m else None
        where = f"{ns}/{name}/{s['name']}"
        # K52 (fixed 2026-12-13): on this host the kubelet reports `.image` as a bare
        # `sha256:<64hex>` for most containers -- no repo, no tag -- and `norm` turned that into the
        # repo "docker.io/library/sha256", so `lookup` missed and the container was reported as "image
        # not in digests.lock" and then SKIPPED, before any digest was compared. 52 of 58 containers
        # took that path while `every_pod_image_digest_matches_lock` still read true. For such a
        # container the identity comes from `imageID`'s registry digest, which pins the content
        # exactly -- a stronger claim than repo:tag, not a weaker one. It still has to be in the lock.
        if re.fullmatch(r"sha256:[0-9a-f]{64}", s["image"].strip()):
            if running is None:
                not_started.append({"container": where, "image": s["image"]})
                continue
            rows = by_digest(running, {"cluster", "k3d-node-image"})
            if not rows:
                bad.append({"container": where, "image": s["image"], "imageID": iid,
                            "problem": "digest not in digests.lock (image reported without a repo)"})
                continue
            r, t = rows[0]
            seen.setdefault(f"{r}:{t}@{running}" if t else f"{r}@{running}", []).append(where)
            verified += 1
            continue
        repo, tag, _ = norm(s["image"])
        locked = lookup(repo, tag, {"cluster", "k3d-node-image"})
        key = f"{repo}:{tag}" if tag else repo
        if not locked:
            bad.append({"container": where, "image": s["image"], "imageID": iid, "problem": "image not in digests.lock"})
            continue
        if running is None:
            not_started.append({"container": where, "image": s["image"]})
            continue
        if running not in {d for _, d in locked}:
            bad.append({"container": where, "image": s["image"], "imageID": iid,
                        "locked": sorted({d for _, d in locked}), "problem": "digest differs from digests.lock"})
            continue
        seen.setdefault(f"{key}@{running}", []).append(where)
        verified += 1

# ---- node containers ---------------------------------------------------------------------------
node_bad, nodes = [], {}
for line in open(f"{w}/nodes.txt"):
    c, img, iid = line.split()
    repo, tag, _ = norm(img)
    locked = {d for _, d in lookup(repo, tag, {"node-container"})}
    nodes[c] = {"image": img, "image_id": iid}
    if iid not in locked:
        node_bad.append({"container": c, "image": img, "image_id": iid, "locked": sorted(locked) or None})

# ---- the locally built test image -----------------------------------------------------------------
srepo, stag, _ = norm(sender)
want_node = {d for _, d in lookup(srepo, stag, {"k3d-node-image"})}
want_host = {d for _, d in lookup(srepo, stag, {"docker-host"})}
node_imgs = dict(l.split() for l in open(f"{w}/node_images.txt") if l.strip())
host_img = open(f"{w}/host_image.txt").read().strip()

checks = {
    "static_pinned_refs_match_lock": not static_bad,
    "every_pod_image_in_lock": not any(b["problem"] == "image not in digests.lock" for b in bad),
    "every_pod_image_digest_matches_lock": not any(b["problem"] != "image not in digests.lock" for b in bad),
    # K52's real damage was vacuity, not noise: 52 of 58 containers were skipped before the digest
    # comparison while the check above still read true. This one fails if any container's digest was
    # not actually compared, so the gate cannot pass by checking nothing again.
    "every_pod_container_digest_was_compared": containers > 0 and verified + len(not_started) == containers,
    "k3d_node_containers_match_lock": bool(nodes) and not node_bad,
    "test_image_in_every_node_matches_lock": bool(node_imgs) and all(v in want_node for v in node_imgs.values()),
    "test_image_on_docker_host_matches_lock": host_img in want_host,
}
r = {"test": "digests", "lock": os.path.relpath(lock_path, trackb), "checks": checks,
     "observed": {
         "static": {"files": len(files), "digest_refs": static_refs, "problems": static_bad},
         "pods": len(pods), "pod_containers": containers, "pod_containers_verified": verified,
         "pod_images_ok": {k: len(v) for k, v in sorted(seen.items())},
         "pod_problems": bad, "pod_containers_not_started": not_started,
         "node_containers": nodes, "node_container_problems": node_bad,
         "test_image": {"ref": sender, "in_nodes": node_imgs, "locked_node": sorted(want_node),
                        "docker_host": host_img, "locked_host": sorted(want_host)}},
     "result": "pass" if all(checks.values()) else "fail"}
print(json.dumps(r, indent=1))
sys.exit(0 if r["result"] == "pass" else 1)
PY
