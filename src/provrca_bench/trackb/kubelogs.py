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

Given a window (K40, decided 13 Dec 2026), a line is kept only if its kubelet timestamp lies in the
closed ``[start, end]``: ``kubectl logs --since-time`` bounds the left edge only, and the post-hoc
read runs after the capture, so an unbounded stream carries up to 83 s of lines from after the
window. The window is optional and absent means no filter, which is what the earlier captures and the
unit tests use. See ``provrca_bench.trackb.window``.

  python -m provrca_bench.trackb.kubelogs RAW_DIR OUT.jsonl [START END]
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from provrca_bench.trackb.window import Window, rfc3339_to_ns

APP_CONTAINERS = {"server", "redis"}
EXCLUDED_DEPLOYMENTS = {"loadgenerator"}


def deployment_of(pod: dict) -> str | None:
    for o in pod["metadata"].get("ownerReferences", []):
        if o["kind"] == "ReplicaSet":
            return o["name"].rsplit("-", 1)[0]
    return None


def stream_name(deployment: str, container: str) -> str:
    return "redis" if (deployment, container) == ("redis-cart", "redis") else deployment


# ``kubectl logs --timestamps`` prefix. A non-blank line without it is not the container's output but
# an error of the log stream itself (e.g. kubelet's "failed to create fsnotify watcher: too many open
# files", which ends the follow): it is never parsed as a record (restart capture, 29 Nov 2026).
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z ")


def is_stream_error(raw: str) -> bool:
    return bool(raw.strip()) and not TS_RE.match(raw)


def stream_errors(raw_dir: str | Path) -> dict:
    """{stream file: {"count", "examples"}} over every raw stream; {} when the capture is clean."""
    out = {}
    for path in sorted((Path(raw_dir) / "logs").glob("*.log")):
        bad = [r.rstrip("\n") for r in open(path, errors="replace") if is_stream_error(r)]
        if bad:
            out[path.name] = {"count": len(bad), "examples": sorted(set(bad))[:3]}
    return out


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


def convert(raw_dir: str | Path, out: str | Path, window: Window | None = None) -> dict:
    """Raw streams -> JSON Lines. With a window, lines outside it are dropped and counted (K40)."""
    raw_dir = Path(raw_dir)
    pods = {p["metadata"]["name"]: p for p in json.loads((raw_dir / "pods.json").read_text())["items"]}
    counts, skipped = {}, {}
    trim = {"field": "timestamp", "unit": "nanoseconds", "unit_per_second": 1_000_000_000,
            "input": 0, "kept": 0, "dropped_before_start": 0, "dropped_after_end": 0,
            "max_before_start_s": 0.0, "max_after_end_s": 0.0, "unparsable_timestamp_kept": 0}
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
                if not raw.strip() or is_stream_error(raw):
                    continue
                ts, msg = parse_line(raw)
                if window is not None:
                    trim["input"] += 1
                    try:
                        t = rfc3339_to_ns(ts)
                    except ValueError:          # a prefix TS_RE matched but strptime cannot read
                        trim["unparsable_timestamp_kept"] += 1
                        trim["kept"] += 1
                        t = None
                    if t is not None:
                        if t < window.start_ns:
                            trim["dropped_before_start"] += 1
                            trim["max_before_start_s"] = max(
                                trim["max_before_start_s"], round((window.start_ns - t) / 1e9, 3))
                            continue
                        if t > window.end_ns:
                            trim["dropped_after_end"] += 1
                            trim["max_after_end_s"] = max(
                                trim["max_after_end_s"], round((t - window.end_ns) / 1e9, 3))
                            continue
                        trim["kept"] += 1
                rec = {"timestamp": ts, "container": name, "k8s_pod": pod,
                       "k8s_container": container, **body_fields(msg)}
                f.write(json.dumps(rec) + "\n")
                n += 1
            counts[name] = counts.get(name, 0) + n
    res = {"lines_by_container": counts, "skipped_streams": skipped}
    if window is not None:
        got = trim["kept"] + trim["dropped_before_start"] + trim["dropped_after_end"]
        if got != trim["input"]:
            raise AssertionError(f"window trim accounting does not close: {got} != {trim['input']}")
        res["window"] = window.as_dict()
        res["window_trim"] = trim
    return res


if __name__ == "__main__":
    if sys.argv[1] == "--stream-errors":
        print(json.dumps(stream_errors(sys.argv[2]), indent=1))
    else:
        w = Window(int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else None
        print(json.dumps(convert(sys.argv[1], sys.argv[2], w)))
