"""Turn the raw ``kubectl logs --timestamps`` files of a Track B capture into JSON Lines for
``rcaeval-convert logs`` (increment 3; review change 5).

The service a line belongs to is taken from the **stream**, never from the log body: the file is
one pod/container stream exported by the operator, and the pod's owner (ReplicaSet ->
Deployment, from ``pods.json``) names the service. Online Boutique v0.9.0 names every app
container ``server``, so the RE2 container name is the deployment's (``frontend``,
``cartservice``, ...); redis-cart's container is ``redis``, as in RE2-OB. Only the app containers
RE2-OB has logs for are kept: no ``istio-proxy`` and no ``loadgenerator`` (RE2-OB has neither).

The body is read only for the message, level and request path (``severity``/``level``,
``http.req.path``), which is what RE2's ``logs.csv`` carries.

  python -m provrca_bench.trackb.kubelogs RAW_DIR OUT.jsonl
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

APP_CONTAINERS = {"server", "redis"}
EXCLUDED_DEPLOYMENTS = {"loadgenerator"}


def deployment_of(pod: dict) -> str | None:
    for o in pod["metadata"].get("ownerReferences", []):
        if o["kind"] == "ReplicaSet":
            return o["name"].rsplit("-", 1)[0]
    return None


def stream_name(deployment: str, container: str) -> str:
    return "redis" if (deployment, container) == ("redis-cart", "redis") else deployment


def parse_line(raw: str) -> tuple[str, str]:
    """``kubectl logs --timestamps`` prefixes each line with an RFC3339Nano time and a space."""
    ts, _, msg = raw.rstrip("\n").partition(" ")
    return ts, msg


def body_fields(msg: str) -> dict:
    try:
        b = json.loads(msg)
    except (json.JSONDecodeError, ValueError):
        return {"message": msg}
    if not isinstance(b, dict):
        return {"message": msg}
    m = b.get("message", b.get("msg"))
    return {"message": m if isinstance(m, str) and m else msg,
            "level": b.get("severity", b.get("level")),
            "req_path": b.get("http.req.path")}


def convert(raw_dir: str | Path, out: str | Path) -> dict:
    raw_dir = Path(raw_dir)
    pods = {p["metadata"]["name"]: p for p in json.loads((raw_dir / "pods.json").read_text())["items"]}
    counts, skipped = {}, {}
    with open(out, "w") as f:
        for path in sorted((raw_dir / "logs").glob("*.log")):
            pod, _, container = path.stem.partition("__")
            dep = deployment_of(pods[pod]) if pod in pods else None
            if dep is None or dep in EXCLUDED_DEPLOYMENTS or container not in APP_CONTAINERS:
                skipped[path.name] = sum(1 for _ in open(path))
                continue
            name = stream_name(dep, container)
            n = 0
            for raw in open(path, errors="replace"):
                if not raw.strip():
                    continue
                ts, msg = parse_line(raw)
                rec = {"timestamp": ts, "container": name, "k8s_pod": pod,
                       "k8s_container": container, **body_fields(msg)}
                f.write(json.dumps(rec) + "\n")
                n += 1
            counts[name] = counts.get(name, 0) + n
    return {"lines_by_container": counts, "skipped_streams": skipped}


if __name__ == "__main__":
    print(json.dumps(convert(sys.argv[1], sys.argv[2])))
