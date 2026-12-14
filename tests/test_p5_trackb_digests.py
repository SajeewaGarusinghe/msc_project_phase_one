"""K52: `check_digests.sh`'s pod loop, tested without a cluster (13 Dec 2026).

The script needs a live cluster, so nothing tested it and a defect that made it stop verifying
survived a migration. Its Python block, though, reads only files: the lock, `pods.json`,
`nodes.txt`, `node_images.txt` and `host_image.txt`. These tests slice **the real block out of the
shipped script** -- not a copy, so the test cannot drift from what runs -- and feed it fixtures.

The defect: on `msc-vm-2` the kubelet reports `.image` as a bare `sha256:<64hex>` for most
containers. `norm()` turned that into the repo `docker.io/library/sha256`, `lookup()` missed, the
container was reported as "image not in digests.lock" and then **skipped before any digest was
compared** -- 52 of 58 containers, while `every_pod_image_digest_matches_lock` still read true.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "trackb" / "scripts" / "check_digests.sh"
D1 = "sha256:" + "1" * 64            # a locked image, pulled by tag (repo:tag@digest in .image)
D2 = "sha256:" + "2" * 64            # a locked image whose .image is a bare digest
D3 = "sha256:" + "3" * 64            # not in the lock at all
SENDER = "trackb/otlp-sender:0.2.0"


def _python_block() -> str:
    """the script's own `python3 - ... <<'PY' ... PY` body, as it ships"""
    text = SCRIPT.read_text()
    m = re.search(r"^python3 - .*<<'PY'\n(.*?)\nPY\n?$", text, re.S | re.M)
    assert m, "the python heredoc moved: this test must be updated with it"
    return m.group(1)


def _run(tmp_path: Path, pods: dict, lock_lines: list[str]) -> tuple[int, dict]:
    w = tmp_path / "w"
    w.mkdir(exist_ok=True)
    (w / "pods.json").write_text(json.dumps(pods))
    (w / "nodes.txt").write_text(f"k3d-trackb-server-0 rancher/k3s:v1.37.2-k3s1 {D1}\n")
    (w / "node_images.txt").write_text(f"k3d-trackb-server-0 {D1}\n")
    (w / "host_image.txt").write_text(D1 + "\n")
    lock = tmp_path / "digests.lock"
    lock.write_text("# fixture\n" + "\n".join(lock_lines) + "\n")
    trackb = tmp_path / "trackb"            # no manifests: the static half has nothing to check
    (trackb / "images" / "otlp-sender").mkdir(parents=True, exist_ok=True)
    (trackb / "images" / "otlp-sender" / "Dockerfile").write_text("FROM scratch\n")
    src = tmp_path / "block.py"
    src.write_text(_python_block())
    p = subprocess.run([sys.executable, str(src), str(lock), str(w), str(trackb), SENDER],
                       capture_output=True, text=True)
    assert p.stdout, p.stderr
    return p.returncode, json.loads(p.stdout)


def _lock(*, sender_digest=D1, extra=()) -> list[str]:
    rows = [
        f"docker.io/rancher/k3s v1.37.2-k3s1 {D1} node-container k3d node",
        f"docker.io/trackb/otlp-sender 0.2.0 {D1} k3d-node-image the test image",
        f"docker.io/trackb/otlp-sender 0.2.0 {sender_digest} docker-host the test image",
        f"ghcr.io/chaos-mesh/chaos-daemon v2.8.8 {D2} cluster pod imageID",
        f"docker.io/istio/proxyv2 1.28.1 {D1} cluster pod imageID",
    ]
    return rows + list(extra)


def _pod(ns, name, containers) -> dict:
    return {"metadata": {"namespace": ns, "name": name},
            "status": {"containerStatuses": [
                {"name": n, "image": img, "imageID": iid} for n, img, iid in containers]}}


def _pods(*pods) -> dict:
    return {"items": list(pods)}


# ---- the defect itself -----------------------------------------------------------------------

def test_a_bare_digest_image_is_identified_by_its_imageID_and_passes(tmp_path):
    """The K52 shape: `.image` carries no repo, so identity comes from `imageID`'s registry digest,
    which pins content exactly. The container must be verified, not skipped."""
    pods = _pods(_pod("chaos-mesh", "chaos-daemon-fr27h",
                      [("chaos-daemon", D2, f"ghcr.io/chaos-mesh/chaos-daemon@{D2}")]))
    rc, r = _run(tmp_path, pods, _lock())
    assert rc == 0 and r["result"] == "pass", r["observed"]["pod_problems"]
    assert r["observed"]["pod_containers"] == r["observed"]["pod_containers_verified"] == 1
    assert r["checks"]["every_pod_container_digest_was_compared"]
    assert not r["observed"]["pod_problems"]


def test_a_bare_digest_not_in_the_lock_fails(tmp_path):
    """The fix must not be a free pass: an unlocked digest with no repo is still a failure."""
    pods = _pods(_pod("ob", "rogue-1", [("server", D3, f"docker.io/evil/thing@{D3}")]))
    rc, r = _run(tmp_path, pods, _lock())
    assert rc == 1 and r["result"] == "fail"
    assert not r["checks"]["every_pod_image_digest_matches_lock"]
    p = r["observed"]["pod_problems"]
    assert len(p) == 1 and "digest not in digests.lock" in p[0]["problem"]


def test_a_bare_digest_locked_only_elsewhere_is_refused(tmp_path):
    """Acceptance is scoped by WHERE, not by "appears somewhere in the lock": the same digest under
    `reference` instead of `cluster` must not let a pod container through."""
    rows = [r.replace(" cluster ", " reference ") if " cluster " in r and D2 in r else r
            for r in _lock()]
    pods = _pods(_pod("chaos-mesh", "chaos-daemon-fr27h",
                      [("chaos-daemon", D2, f"ghcr.io/chaos-mesh/chaos-daemon@{D2}")]))
    rc, r = _run(tmp_path, pods, rows)
    assert rc == 1 and not r["checks"]["every_pod_image_digest_matches_lock"]


# ---- the vacuity the defect caused ------------------------------------------------------------

def test_the_coverage_check_fails_when_a_container_is_not_compared(tmp_path):
    """K52's real damage: containers skipped before the comparison while the digest check still read
    true. A skipped container now fails `every_pod_container_digest_was_compared` by itself."""
    pods = _pods(_pod("ob", "a-1", [("server", "docker.io/istio/proxyv2:1.28.1", f"docker.io/istio/proxyv2@{D1}")]),
                 _pod("ob", "b-1", [("server", "docker.io/unlisted/thing:1", f"docker.io/unlisted/thing@{D3}")]))
    rc, r = _run(tmp_path, pods, _lock())
    assert rc == 1
    assert not r["checks"]["every_pod_image_in_lock"]
    assert not r["checks"]["every_pod_container_digest_was_compared"]
    assert r["observed"]["pod_containers"] == 2 and r["observed"]["pod_containers_verified"] == 1


def test_an_empty_cluster_cannot_pass_the_coverage_check(tmp_path):
    """No containers at all is not evidence that every container is pinned."""
    rc, r = _run(tmp_path, _pods(), _lock())
    assert not r["checks"]["every_pod_container_digest_was_compared"] and rc == 1


def test_a_container_not_started_is_not_counted_as_verified(tmp_path):
    """No `imageID` yet: neither a pass nor a failure, and it must not inflate the verified count."""
    pods = _pods(_pod("ob", "pending-1", [("server", D2, "")]),
                 _pod("ob", "a-1", [("server", "docker.io/istio/proxyv2:1.28.1", f"docker.io/istio/proxyv2@{D1}")]))
    rc, r = _run(tmp_path, pods, _lock())
    assert rc == 0 and r["result"] == "pass"
    assert r["observed"]["pod_containers"] == 2 and r["observed"]["pod_containers_verified"] == 1
    assert len(r["observed"]["pod_containers_not_started"]) == 1


# ---- what must keep working -------------------------------------------------------------------

def test_the_repo_tag_path_still_verifies_and_still_catches_a_wrong_digest(tmp_path):
    """The pre-existing path -- `.image` as repo:tag -- is untouched, including its mismatch case."""
    good = _pods(_pod("ob", "a-1", [("istio-proxy", "docker.io/istio/proxyv2:1.28.1",
                                     f"docker.io/istio/proxyv2@{D1}")]))
    rc, r = _run(tmp_path, good, _lock())
    assert rc == 0 and r["observed"]["pod_containers_verified"] == 1
    wrong = _pods(_pod("ob", "a-1", [("istio-proxy", "docker.io/istio/proxyv2:1.28.1",
                                      f"docker.io/istio/proxyv2@{D3}")]))
    rc, r = _run(tmp_path, wrong, _lock())
    assert rc == 1 and not r["checks"]["every_pod_image_digest_matches_lock"]
    assert r["observed"]["pod_problems"][0]["problem"] == "digest differs from digests.lock"


def test_init_and_ephemeral_containers_are_counted_too(tmp_path):
    """Every container of every pod: init and ephemeral included, as the header claims."""
    pod = {"metadata": {"namespace": "ob", "name": "a-1"},
           "status": {"initContainerStatuses": [
                          {"name": "istio-validation", "image": D2,
                           "imageID": f"ghcr.io/chaos-mesh/chaos-daemon@{D2}"}],
                      "containerStatuses": [
                          {"name": "server", "image": "docker.io/istio/proxyv2:1.28.1",
                           "imageID": f"docker.io/istio/proxyv2@{D1}"}],
                      "ephemeralContainerStatuses": [
                          {"name": "debug", "image": D2,
                           "imageID": f"ghcr.io/chaos-mesh/chaos-daemon@{D2}"}]}}
    rc, r = _run(tmp_path, _pods(pod), _lock())
    assert rc == 0 and r["observed"]["pod_containers"] == r["observed"]["pod_containers_verified"] == 3


@pytest.mark.parametrize("ref,expected_repo", [
    ("nginx", "docker.io/library/nginx"),
    ("istio/proxyv2:1.28.1", "docker.io/istio/proxyv2"),
    ("ghcr.io/chaos-mesh/chaos-daemon:v2.8.8", "ghcr.io/chaos-mesh/chaos-daemon"),
])
def test_norm_still_qualifies_ordinary_references(tmp_path, ref, expected_repo):
    """`norm` is left alone: the fix sidesteps it for bare digests rather than changing what a
    reference means."""
    ns = {}
    exec(compile(_python_block().split("lock = []")[0].replace(
        "lock_path, w, trackb, sender = sys.argv[1:5]", "lock_path = w = trackb = sender = ''"),
        "block", "exec"), ns)
    assert ns["norm"](ref)[0] == expected_repo
