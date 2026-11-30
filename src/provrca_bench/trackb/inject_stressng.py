"""Scripted stress-ng injector for the Track B disk and socket faults (decisions log 2026-11-29,
"Disk and socket faults", decision 2; senior review of the plan, finding 4).

Chaos Mesh 2.8.8 drops ``stressngStressors`` (a StressChaos with it applies, reports AllInjected and
runs nothing), so these two fault types run chaos-daemon's own stress-ng the way chaos-daemon runs
the cpu stressor: from the chaos-daemon pod on the target's node, ``nsexec`` into the target
container's pid and net namespaces, move the shell into the target container's cgroup, exec
stress-ng. cAdvisor then charges the IO / sockets / CPU to the target's ``server`` container.
Temp files are written under a per-run directory on chaos-daemon's filesystem (the target rootfs is
read-only); the IO is still charged to the target cgroup.

Safeguards, all in code:
* pre-flight: exactly one target pod; records pod uid, container id, restart count, cgroup path,
  node, chaos-daemon pod and image, stress-ng path, version and sha256, the exact argv; refuses if any
  stress-ng already runs on any node;
* fail-closed start check: within START_TIMEOUT (10 s) of the exec the expected stress-ng PIDs are
  in the target ``cgroup.procs`` (parent + workers: hdd N, sock 2N, cpu N) AND the signature moved,
  measured on the stress-ng workers themselves (build review 4: app activity cannot pass it): disk:
  workers' /proc read_bytes + write_bytes >= 1 MiB; socket: workers' socket fds >= N; cpu: workers'
  CPU ticks > 0. Otherwise everything is killed, exit 1;
* every POLL (15 s): pod uid, container id and restart count unchanged, every recorded PID alive,
  and the workers' summed CPU ticks advanced since the last poll (build review 5); a failure marks
  the run invalid and stops it;
* the stress-ng sha256 is pinned (STRESS_NG_SHA256); the device check (decisions log "Incident
  validity rules", decision 4) runs in the preflight over the last 10 min, and for a disk fault on
  the target over the fault window;
* ``--start-at EPOCH``: preflight first, exec at EPOCH (the nominal inject time); invalid if the
  first worker starts more than 5 s after it (decision 3);
* dead-man switch: stress-ng's own ``--timeout`` = duration + DEADMAN s, so it ends even if this
  process is SIGKILLed;
* stop and cleanup by recorded PIDs (TERM, then KILL), from a ``finally`` reached on normal end,
  exceptions, SIGINT, SIGTERM and SIGHUP (the first signal ignores further ones before raising);
  any stress-ng PID new in the target cgroup is included, and any stress-ng / sh / nsexec process
  whose command line carries the run's unique temp path (a stop during the start); the kubectl
  exec runs in its own session, so a terminal Ctrl-C does not orphan the remote command. The kill
  is repeated in every verification iteration. Verified: no stress-ng left in the cgroup (other new
  PIDs are listed, not failed), no stress-ng on any k3d node, the unique temp directory removed,
  no stress-ng temp files in chaos-daemon's /tmp. Unverified cleanup: wait until the dead-man
  time + 10 s (the lock stays held), kill by key and re-scan, then exit 2;
* times: ``exec_issued`` (kubectl exec started) and ``first_worker_started`` (the kernel start
  time of the earliest worker, /proc/PID/stat); ``inject_time`` = first_worker_started. The fault
  is stopped at inject_time + duration;
* during the fault, every fault type: collector lag samples (now - newest span end in the
  collector file's last line) every POLL; after it, decision 2 (as amended) parts (ii) `up` of the
  node's cAdvisor / node-exporter jobs and (iii) collector lag, over the fault window and the equal
  window before it; raw cAdvisor sample counts and gaps are reported descriptively. Part (i), on
  the exported metrics.csv, runs in export_case.sh.

Output (DIR): injector.json (plan, identity, epochs, pids, start check, samples, scrape check,
cleanup, valid, actions; ``stress.json``-like), injector-actions.jsonl (streamed as it happens),
stressng.log. Exit 0 valid, 1 not started / invalid, 2 cleanup not verified.

Run through ``trackb/scripts/inject_stressng.sh`` (cluster lock, PATH, context).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

STRESS_NG_SHA256 = "4ffecd7d6ccb833c71c9ac7bb1b811ea19312b2fa528d2ee78796240f5df85a3"  # chaos-daemon v2.8.8, 0.15.06
MIN_DISK_BYTES = 2**20
USER_HZ = 100            # /proc/PID/stat clock ticks on Linux x86_64 (getconf is absent on k3s nodes)
DISK_DEVICE = "8:0"      # /dev/sda; /dev/dm-0 (252:0) carries the same bytes (make_queries.py)
OB_NS = "ob"
DAEMON_NS = "chaos-mesh"
STRESS_COMM = "stress-ng"
REPO = Path(__file__).resolve().parents[3]
TEMPLATES = REPO / "trackb" / "chaos" / "templates"
FAULT_TEMPLATE = {"disk": "disk.yaml", "socket": "socket.yaml", "cpu": "cpu.yaml"}


class Stop(Exception):
    """raised by the signal handlers so the finally block runs the cleanup"""


# ---- pure helpers (unit-tested) -------------------------------------------------------------

def stressor_argv(fault: str, template_text: str, workers: int | None = None) -> list[str]:
    """stress-ng stressor arguments from the committed template (stressngStressors for disk and
    socket; stressors.cpu for cpu). ``workers`` replaces the worker count (decision 6's ladder)."""
    if fault in ("disk", "socket"):
        m = re.search(r'^\s*stressngStressors:\s*"([^"]+)"', template_text, re.M)
        if not m:
            raise ValueError(f"no stressngStressors in the {fault} template")
        argv = shlex.split(m.group(1))
    elif fault == "cpu":
        m = re.search(r"cpu:\s*\{\s*workers:\s*(\d+),\s*load:\s*(\d+)\s*\}", template_text)
        if not m:
            raise ValueError("no stressors.cpu in the cpu template")
        argv = ["--cpu", m.group(1), "--cpu-load", m.group(2)]
    else:
        raise ValueError(f"unsupported fault {fault}")
    if workers is not None:
        if workers < 1:
            raise ValueError("workers must be >= 1 (stress-ng reads 0 as one per CPU)")
        argv[1] = str(workers)
    expected_workers(argv)      # validates the form
    return argv


def expected_workers(argv: list[str]) -> int:
    """worker processes stress-ng forks: --hdd N -> N, --sock N -> 2N (client + server), --cpu N -> N"""
    if len(argv) < 2 or argv[0] not in ("--hdd", "--sock", "--cpu") or not argv[1].isdigit() or int(argv[1]) < 1:
        raise ValueError(f"unsupported stressor argv {argv!r}: first option must be --hdd/--sock/--cpu N with N >= 1")
    n = int(argv[1])
    return 2 * n if argv[0] == "--sock" else n


def parse_io_stat(lines: list[str]) -> dict[str, dict[str, int]]:
    out = {}
    for ln in lines:
        parts = ln.split()
        if not parts or ":" not in parts[0]:
            continue
        out[parts[0]] = {k: int(v) for k, _, v in (p.partition("=") for p in parts[1:]) if v.isdigit()}
    return out


def io_bytes(io: dict[str, dict[str, int]], dev: str = DISK_DEVICE) -> int:
    d = io.get(dev, {})
    return d.get("rbytes", 0) + d.get("wbytes", 0)


def parse_stat(line: str) -> dict:
    """/proc/PID/stat -> pid, comm, state, cpu ticks (utime+stime), start ticks since boot"""
    pid, rest = line.split(" ", 1)
    comm = rest[rest.index("(") + 1: rest.rindex(")")]
    f = rest[rest.rindex(")") + 2:].split()      # f[0] is field 3 (state)
    return {"pid": int(pid), "comm": comm, "state": f[0],
            "cpu_ticks": int(f[11]) + int(f[12]),          # fields 14, 15
            "start_ticks": int(f[19])}                      # field 22


def parse_snapshot(text: str) -> dict:
    """the node-side snapshot script's output (see NODE_SNAPSHOT)"""
    s = {"procs": [], "io": {}, "pids": {}, "btime": None, "cpu_usage_usec": None, "sockfds": 0,
         "cgroup_exists": True}
    io_lines = []
    for ln in text.splitlines():
        tag, _, rest = ln.partition(" ")
        if tag == "btime":
            s["btime"] = int(rest)
        elif tag == "nocgroup":
            s["cgroup_exists"] = False
        elif tag == "procs":
            s["procs"] = [int(x) for x in rest.split()]
        elif tag == "io":
            io_lines.append(rest)
        elif tag == "usage_usec":
            s["cpu_usage_usec"] = int(rest)
        elif tag == "stat":
            try:
                st = parse_stat(rest)
            except (ValueError, IndexError):
                continue
            s["pids"].setdefault(st["pid"], {}).update(st)
        elif tag == "fds":
            pid, n = rest.split()
            s["pids"].setdefault(int(pid), {})["sockfds"] = int(n)
            s["sockfds"] += int(n)
        elif tag == "pio":
            pid, *rw = rest.split()
            if len(rw) == 2:
                s["pids"].setdefault(int(pid), {}).update({"read_bytes": int(rw[0]), "write_bytes": int(rw[1])})
        elif tag == "cmd":
            pid, _, cmd = rest.partition(" ")
            s["pids"].setdefault(int(pid), {})["cmdline"] = cmd.strip()
    s["io"] = parse_io_stat(io_lines)
    return s


def new_stress_pids(pre_procs: list[int], snap: dict) -> list[int]:
    pre = set(pre_procs)
    return sorted(p for p in snap["procs"] if p not in pre
                  and snap["pids"].get(p, {}).get("comm", "").startswith(STRESS_COMM))


def split_parent_workers(pids: list[int], snap: dict) -> tuple[int | None, list[int]]:
    """the parent's comm is exactly 'stress-ng'; workers are 'stress-ng-<stressor>'"""
    parent = [p for p in pids if snap["pids"][p]["comm"] == STRESS_COMM]
    workers = [p for p in pids if snap["pids"][p]["comm"] != STRESS_COMM]
    return (parent[0] if len(parent) == 1 else None), workers


def start_epoch(start_ticks: int, boot_epoch: float, hz: int = USER_HZ) -> float:
    return boot_epoch + start_ticks / hz


def signature(fault: str, snap: dict, workers: list[int], instances: int) -> dict:
    """the fault's own signal, measured on the stress-ng workers only (never the app's activity)"""
    w = [snap["pids"].get(p, {}) for p in workers]
    if fault == "disk":
        b = sum(x.get("read_bytes", 0) + x.get("write_bytes", 0) for x in w)
        return {"metric": "workers' /proc read_bytes+write_bytes", "value": b, "threshold": MIN_DISK_BYTES,
                "moved": bool(workers) and b >= MIN_DISK_BYTES}
    if fault == "socket":
        n = sum(x.get("sockfds", 0) for x in w)
        return {"metric": "workers' socket fds", "value": n, "threshold": instances,
                "moved": bool(workers) and n >= instances}
    ticks = sum(x.get("cpu_ticks", 0) for x in w)
    return {"metric": "workers' utime+stime ticks", "value": ticks, "threshold": 1,
            "moved": bool(workers) and ticks > 0}


def worker_ticks(snap: dict, workers: list[int]) -> int:
    return sum(snap["pids"].get(p, {}).get("cpu_ticks", 0) for p in workers)


def liveness_problem(prev_ticks: int | None, ticks: int, alive: list[int], recorded: list[int]) -> str | None:
    """build review 5: all recorded PIDs alive and the workers' CPU ticks advanced since the last poll"""
    if len(alive) != len(recorded):
        return f"stress-ng processes exited early: alive {alive} of {recorded}"
    if prev_ticks is not None and ticks <= prev_ticks:
        return f"stress-ng workers made no CPU progress since the last poll ({prev_ticks} -> {ticks} ticks)"
    return None


def start_check(expected: int, pids: list[int], parent, workers, sig: dict) -> dict:
    ok_pids = parent is not None and len(workers) == expected and len(pids) == expected + 1
    return {"expected_workers": expected, "found_pids": pids, "parent": parent, "workers": workers,
            "pids_ok": ok_pids, "signature": sig, "passed": bool(ok_pids and sig.get("moved"))}


def cleanup_verdict(pre_procs, post_procs, node_stress: dict, tmp_left: list[str], cgroup_exists=True,
                    post_comms: dict | None = None) -> dict:
    """verified when no stress-ng is left in the cgroup or on any node and no temp files remain.
    New non-stress-ng PIDs in the cgroup (the app's own) are listed, not failed (build review)."""
    post_comms = post_comms or {}
    new = sorted(set(post_procs) - set(pre_procs))
    new_stress = [p for p in new if str(post_comms.get(p, "")).startswith(STRESS_COMM)]
    stress_any = {n: v for n, v in node_stress.items() if v}
    restored = (not cgroup_exists) or not new_stress
    return {"cgroup_procs_pre": sorted(pre_procs), "cgroup_procs_post": sorted(post_procs),
            "cgroup_exists": cgroup_exists, "cgroup_restored": restored,
            "new_non_stress_pids": [p for p in new if p not in new_stress],
            "pre_pids_gone": sorted(set(pre_procs) - set(post_procs)),
            "stress_ng_left": stress_any, "temp_left": tmp_left,
            "verified": bool(restored and not stress_any and not tmp_left)}


def newest_span_end(line: str) -> float | None:
    """newest endTimeUnixNano in one OTLP JSON line, in seconds"""
    ends = [int(x) for x in re.findall(r'"endTimeUnixNano"\s*:\s*"?(\d+)', line)]
    return max(ends) / 1e9 if ends else None


# ---- node-side scripts ------------------------------------------------------------------------

# $1 = cgroup dir. One line per fact; parsed by parse_snapshot.
NODE_SNAPSHOT = r'''
CG=$1
echo "btime $(awk '/^btime/{print $2}' /proc/stat)"
[ -d "$CG" ] || { echo nocgroup; exit 0; }
echo "procs $(tr '\n' ' ' < "$CG/cgroup.procs")"
while read -r l; do echo "io $l"; done < "$CG/io.stat"
awk '/^usage_usec/{print "usage_usec", $2}' "$CG/cpu.stat"
for p in $(cat "$CG/cgroup.procs"); do
  [ -r /proc/$p/stat ] || continue
  echo "stat $(cat /proc/$p/stat 2>/dev/null)"
  echo "fds $p $(ls -l /proc/$p/fd 2>/dev/null | grep -c socket:)"
  echo "cmd $p $(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | cut -c1-200)"
  echo "pio $p $(awk '/^read_bytes/{r=$2} /^write_bytes/{w=$2} END{print r+0, w+0}' /proc/$p/io 2>/dev/null)"
done
'''
# $1 = the run's unique key (temp path), $2 = signal: signal every stress-ng / sh / nsexec whose
# command line carries the key; prints the PIDs signalled
NODE_KILL_BY_KEY = r'''
key=$1; sig=$2
for d in /proc/[0-9]*; do
  c=$(cat $d/comm 2>/dev/null) || continue
  case "$c" in stress-ng*|sh|nsexec) ;; *) continue;; esac
  if tr '\0' ' ' < $d/cmdline 2>/dev/null | grep -qF -- "$key"; then
    p=${d#/proc/}; [ "$p" = "$$" ] && continue
    kill -s $sig $p 2>/dev/null && echo $p
  fi
done
'''
NODE_STRESS_SCAN = r'''
for d in /proc/[0-9]*; do c=$(cat $d/comm 2>/dev/null) || continue
  case "$c" in stress-ng*) echo "${d#/proc/} $c";; esac; done
'''


class Injector:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.actions_f = open(self.out / "injector-actions.jsonl", "a")
        self.log = {"tool": "inject_stressng", "plan": {}, "identity": {}, "epochs": {}, "pids": {},
                    "start_check": None, "samples": [], "collector_lag": [], "validity": None,
                    "device_check": None,
                    "cleanup": None, "valid": False, "invalid_reasons": [], "warnings": [], "actions": []}
        self.proc = None
        self.recorded: list[int] = []
        self.pre = None
        self.node = None
        self.cg = None
        self.tmpdir = None
        self.daemon = None
        self.cleaned = False
        self.boot = None

    # -- plumbing
    def note(self, action, details=None):
        e = {"t": time.time(), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": action,
             "details": details}
        self.log["actions"].append(e)
        self.actions_f.write(json.dumps(e) + "\n")
        self.actions_f.flush()
        print(f"[inject_stressng] {e['utc']} {action} {json.dumps(details) if details else ''}", file=sys.stderr)

    def invalid(self, why):
        if why not in self.log["invalid_reasons"]:
            self.log["invalid_reasons"].append(why)
            self.note("invalid", {"reason": why})

    def k(self, *args, timeout=60, check=True, inp=None) -> str:
        r = subprocess.run(["kubectl", "--context", self.a.context, *args], capture_output=True, text=True,
                           timeout=timeout, input=inp)
        if check and r.returncode:
            raise RuntimeError(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout

    def node_sh(self, node, script, *args, timeout=30) -> str:
        r = subprocess.run(["docker", "exec", node, "sh", "-c", script, "sh", *args], capture_output=True,
                           text=True, timeout=timeout)
        if r.returncode:
            raise RuntimeError(f"docker exec {node}: {r.stderr.strip()}")
        return r.stdout

    def daemon_sh(self, script, timeout=30, check=True) -> str:
        return self.k("-n", DAEMON_NS, "exec", self.daemon, "--", "sh", "-c", script, timeout=timeout, check=check)

    def snap(self) -> dict:
        return parse_snapshot(self.node_sh(self.node, NODE_SNAPSHOT, self.cg))

    def calibrate_boot(self, n=5) -> dict:
        """boot epoch on this host's wall clock: now - /proc/uptime, taken at the midpoint of the
        docker exec with the shortest round trip (btime in /proc/stat is whole seconds only)"""
        best = None
        for _ in range(n):
            t0 = time.time()
            up = float(self.node_sh(self.node, "cut -d' ' -f1 /proc/uptime").strip())
            t1 = time.time()
            if best is None or t1 - t0 < best[1]:
                best = ((t0 + t1) / 2 - up, t1 - t0)
        return {"boot_epoch": best[0], "round_trip_s": best[1], "uncertainty_s": best[1] / 2 + 0.01}

    def nodes(self) -> list[str]:
        return self.k("get", "nodes", "-o", "jsonpath={.items[*].metadata.name}").split()

    def stress_on_nodes(self) -> dict[str, list[str]]:
        return {n: self.node_sh(n, NODE_STRESS_SCAN).split("\n")[:-1] for n in self.nodes()}

    def pod_state(self) -> dict:
        p = json.loads(self.k("-n", OB_NS, "get", "pod", self.log["identity"]["pod"], "-o", "json", check=False) or "{}")
        cs = [c for c in p.get("status", {}).get("containerStatuses", []) if c["name"] == self.a.container]
        return {"uid": p.get("metadata", {}).get("uid"),
                "deleting": bool(p.get("metadata", {}).get("deletionTimestamp")),
                "container_id": (cs[0].get("containerID") or "").removeprefix("containerd://") if cs else None,
                "restart_count": cs[0].get("restartCount") if cs else None}

    # -- phases
    def preflight(self):
        a = self.a
        tmpl = (Path(a.templates) / FAULT_TEMPLATE[a.fault]).read_text()
        argv = stressor_argv(a.fault, tmpl, a.workers)
        expected = expected_workers(argv)
        pods = json.loads(self.k("-n", OB_NS, "get", "pod", "-l", f"app={a.target}", "-o", "json"))["items"]
        if len(pods) != 1:
            raise RuntimeError(f"{len(pods)} pods with app={a.target}; exactly one required")
        p = pods[0]
        if p["status"].get("phase") != "Running" or p["metadata"].get("deletionTimestamp"):
            raise RuntimeError(f"target pod {p['metadata']['name']} not Running")
        cs = [c for c in p["status"]["containerStatuses"] if c["name"] == a.container]
        if not cs or not cs[0].get("ready") or not cs[0].get("containerID"):
            raise RuntimeError(f"container {a.container} not ready")
        self.node = p["spec"]["nodeName"]
        uid, cid = p["metadata"]["uid"], cs[0]["containerID"].removeprefix("containerd://")
        ds = json.loads(self.k("-n", DAEMON_NS, "get", "pod", "-l", "app.kubernetes.io/component=chaos-daemon",
                               "--field-selector", f"spec.nodeName={self.node},status.phase=Running", "-o", "json"))["items"]
        if len(ds) != 1:
            raise RuntimeError(f"{len(ds)} running chaos-daemon pods on {self.node}")
        self.daemon = ds[0]["metadata"]["name"]
        self.cg = self.node_sh(self.node, 'ls -d /sys/fs/cgroup/kubepods/*/pod"$1"/"$2" 2>/dev/null || '
                                          'ls -d /sys/fs/cgroup/kubepods/pod"$1"/"$2"', uid, cid).strip()
        if not self.cg.startswith("/sys/fs/cgroup/") or "\n" in self.cg:
            raise RuntimeError(f"cgroup of {cid} not found: {self.cg!r}")
        left = {n: v for n, v in self.stress_on_nodes().items() if v}
        if left:
            raise RuntimeError(f"stress-ng already running before the fault: {left}")
        bin_path = self.daemon_sh("command -v stress-ng").strip()
        version = self.daemon_sh("stress-ng --version").strip()
        raw = subprocess.run(["kubectl", "--context", a.context, "-n", DAEMON_NS, "exec", self.daemon, "--", "cat", bin_path],
                             capture_output=True, timeout=60, check=True).stdout
        sha = hashlib.sha256(raw).hexdigest()
        sha_in_pod = self.daemon_sh(f"sha256sum {shlex.quote(bin_path)}").split()[0]
        if sha != sha_in_pod:
            raise RuntimeError("stress-ng sha256 differs between the copy and the pod's own sha256sum")
        if sha != a.stress_ng_sha256:
            raise RuntimeError(f"stress-ng sha256 {sha} is not the pinned {a.stress_ng_sha256}")
        if a.prom_url:
            from provrca_bench.trackb import incident_checks as ic
            now = time.time()
            dc = ic.probe_devices(a.prom_url, now - 600, now, self.node)
            self.log["device_check"] = {"preflight": dc}
            if not dc["passed"]:
                raise RuntimeError(f"device check failed: {dc['reasons']}")
        elif not a.no_prom:
            raise RuntimeError("no --prom-url: the device and validity checks need Prometheus")
        self.pre = self.snap()
        self.boot = self.calibrate_boot()
        if not self.pre["procs"]:
            raise RuntimeError("target cgroup has no processes")
        tpid = self.pre["procs"][0]
        self.tmpdir = f"/tmp/trackb-inject-{time.time_ns()}-{a.fault}-{a.target}"
        timeout = a.duration + a.deadman
        stress = ["stress-ng", *argv, "--temp-path", self.tmpdir, "--timeout", f"{timeout}s", "--metrics-brief"]
        cg_daemon = "/host-sys/fs/cgroup" + self.cg.removeprefix("/sys/fs/cgroup")
        inner = (f"echo 0 > {shlex.quote(cg_daemon)}/cgroup.procs && cd {shlex.quote(self.tmpdir)} && exec "
                 + " ".join(shlex.quote(x) for x in stress))
        self.exec_cmd = ["kubectl", "--context", a.context, "-n", DAEMON_NS, "exec", self.daemon, "--",
                         "/usr/local/bin/nsexec", "-n", f"/proc/{tpid}/ns/net", "-p", f"/proc/{tpid}/ns/pid", "--",
                         "sh", "-c", inner]
        self.expected = expected
        self.instances = int(argv[1])
        self.ident_cid = cid
        self.log["plan"] = {"fault": a.fault, "target": a.target, "container": a.container, "duration_s": a.duration,
                            "stressors": argv, "workers_override": a.workers, "expected_workers": expected,
                            "deadman_timeout_s": timeout, "start_timeout_s": a.start_timeout, "poll_s": a.poll,
                            "start_at": a.start_at, "stress_ng_sha256_pinned": a.stress_ng_sha256,
                            "template": FAULT_TEMPLATE[a.fault], "disk_device": DISK_DEVICE,
                            "design": "stress-ng from chaos-daemon, nsexec into the target's pid+net namespaces, "
                                      "shell joins the target container cgroup then execs stress-ng (decision 2)"}
        self.log["identity"] = {
            "pod": p["metadata"]["name"], "pod_uid": uid, "container": a.container, "container_id": cid,
            "restart_count": cs[0].get("restartCount"), "node": self.node, "cgroup": self.cg,
            "target_pid": tpid, "chaos_daemon_pod": self.daemon, "chaos_daemon_image": ds[0]["status"]["containerStatuses"][0].get("imageID"),
            "stress_ng_path": bin_path, "stress_ng_version": version, "stress_ng_sha256": sha,
            "argv": self.exec_cmd[self.exec_cmd.index("--") + 1:], "temp_dir_in_daemon": self.tmpdir}
        self.log["pre"] = {"cgroup_procs": self.pre["procs"], "io": self.pre["io"], "sockfds": self.pre["sockfds"],
                           "cpu_usage_usec": self.pre["cpu_usage_usec"]}
        self.note("preflight_ok", {"pod": p["metadata"]["name"], "node": self.node, "argv": stress})

    def start(self):
        a = self.a
        self.daemon_sh(f"mkdir -p {shlex.quote(self.tmpdir)}")
        if a.start_at:
            wait = a.start_at - time.time()
            if wait < 0:
                self.invalid(f"preflight ended {-wait:.1f}s after the start epoch")
                return False
            self.note("waiting_for_start_epoch", {"start_at": a.start_at, "wait_s": round(wait, 2)})
            time.sleep(wait)
            # the target must still be the pod and container the preflight recorded
            st = self.pod_state()
            if st["container_id"] != self.ident_cid or st["uid"] != self.log["identity"]["pod_uid"]:
                self.invalid(f"target changed between preflight and start: {st}")
                return False
            self.pre = self.snap()
            self.log["pre"]["cgroup_procs_at_exec"] = self.pre["procs"]
        logf = open(self.out / "stressng.log", "w")
        t_exec = time.time()
        # own session: a Ctrl-C to the terminal's process group does not reach kubectl exec
        self.proc = subprocess.Popen(self.exec_cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=True)
        self.log["epochs"]["exec_issued"] = t_exec
        self.log["epochs"]["nominal"] = a.start_at or t_exec
        self.note("exec_issued")
        deadline = t_exec + a.start_timeout
        chk = None
        while True:
            s = self.snap()
            pids = new_stress_pids(self.pre["procs"], s)
            self.recorded = sorted(set(self.recorded) | set(pids))
            parent, workers = split_parent_workers(pids, s) if pids else (None, [])
            sig = signature(a.fault, s, workers, self.instances)
            chk = start_check(self.expected, pids, parent, workers, sig)
            if chk["passed"] or time.time() >= deadline or self.proc.poll() is not None:
                break
            time.sleep(0.5)
        chk["checked_at"] = time.time()
        chk["seconds_after_exec"] = round(chk["checked_at"] - t_exec, 2)
        self.log["start_check"] = chk
        if not chk["passed"]:
            self.invalid(f"start check failed within {a.start_timeout}s: pids_ok={chk['pids_ok']} "
                         f"signature_moved={chk['signature'].get('moved')} exec_exit={self.proc.poll()}")
            return False
        b = self.boot["boot_epoch"]
        first = min(start_epoch(s["pids"][p]["start_ticks"], b) for p in chk["workers"])
        self.log["pids"] = {"parent": chk["parent"], "workers": chk["workers"],
                            "start_epochs": {str(p): start_epoch(s["pids"][p]["start_ticks"], b) for p in chk["found_pids"]}}
        self.log["epochs"].update({"first_worker_started": first, "inject_time": first,
                                   "inject_time_definition": "first worker started: kernel start time (/proc/PID/stat) "
                                                             "+ boot epoch (now - /proc/uptime)",
                                   "boot_calibration": self.boot})
        self.note("started", {"inject_time": first, "exec_to_first_worker_s": round(first - t_exec, 3),
                              "pids": chk["found_pids"], "signature": chk["signature"]})
        from provrca_bench.trackb import incident_checks as ic
        iv = ic.inject_verdict(self.log["epochs"]["nominal"], t_exec, first, "first stress-ng worker started")
        self.log["inject_check"] = iv
        for r in iv["reasons"]:
            self.invalid(r)
        self.last_ticks = worker_ticks(s, chk["workers"])
        return True

    def run_fault(self):
        a = self.a
        ident = self.log["identity"]
        end = self.log["epochs"]["inject_time"] + a.duration
        while True:
            now = time.time()
            if now >= end:
                break
            time.sleep(min(a.poll, end - now))
            st = self.pod_state()
            s = self.snap() if st["container_id"] == ident["container_id"] else None
            alive = [p for p in self.recorded if s and s["pids"].get(p, {}).get("comm", "").startswith(STRESS_COMM)]
            ticks = worker_ticks(s, self.log["pids"]["workers"]) if s else 0
            sample = {"t": time.time(), "pod": st, "alive": alive, "worker_ticks": ticks}
            if s:
                sample.update({"io_bytes": io_bytes(s["io"]), "sockfds": s["sockfds"], "cpu_usage_usec": s["cpu_usage_usec"],
                               "cgroup_procs": len(s["procs"])})
            lag = self.collector_lag()
            if lag is not None:
                self.log["collector_lag"].append({"t": time.time(), "lag_s": lag})
                sample["collector_lag_s"] = lag
            self.log["samples"].append(sample)
            if st["uid"] != ident["pod_uid"] or st["container_id"] != ident["container_id"] or st["deleting"]:
                self.invalid(f"target pod/container changed during the fault: {st}")
                return
            if st["restart_count"] != ident["restart_count"]:
                self.invalid(f"target container restarted during the fault: {st['restart_count']}")
                return
            if time.time() < end - 1:
                prob = liveness_problem(self.last_ticks, ticks, alive, self.recorded)
                if prob:
                    self.invalid(prob)
                    return
            self.last_ticks = ticks
        self.log["epochs"]["stop_issued"] = time.time()
        self.note("duration_reached")

    def collector_lag(self):
        try:
            pod = self.k("-n", "observability", "get", "pod", "-l", "app=otel-collector", "--field-selector=status.phase=Running",
                         "-o", "jsonpath={.items[0].metadata.name}", timeout=20).strip()
            line = self.k("-n", "observability", "exec", pod, "-c", "filereader", "--", "sh", "-c",
                          "tail -n 1 /data/otlp-traces.jsonl", timeout=30)
            t = newest_span_end(line)
            return round(time.time() - t, 2) if t else None
        except Exception as e:            # descriptive only; never stops a fault
            self.log["warnings"].append(f"collector lag not measured: {e}")
            return None

    def kill_by_key(self, sig_name="KILL") -> list[int]:
        if not (self.node and self.tmpdir):
            return []
        try:
            done = [int(x) for x in self.node_sh(self.node, NODE_KILL_BY_KEY, self.tmpdir, sig_name).split()]
        except Exception as e:
            self.log["warnings"].append(f"kill by key failed: {e}")
            return []
        if done:
            self.note(f"kill_by_key_{sig_name.lower()}", {"pids": done})
        return done

    def kill_recorded(self):
        """TERM the recorded stress-ng PIDs (and any new stress-ng PID in the target cgroup), wait,
        then KILL what is left. A PID is signalled only while its comm is still stress-ng*. Then
        anything still carrying the run's unique temp path is killed (KILL)."""
        try:
            self._kill_recorded()
        finally:
            self.kill_by_key("KILL")

    def _kill_recorded(self):
        if not (self.node and self.cg and self.pre):
            return
        for sig_name, wait in (("TERM", 5.0), ("KILL", 5.0)):
            try:
                s = self.snap()
            except Exception as e:
                self.log["warnings"].append(f"snapshot failed during stop: {e}")
                return
            cand = sorted(set(self.recorded) | set(new_stress_pids(self.pre["procs"], s)))
            live = [p for p in cand if s["pids"].get(p, {}).get("comm", "").startswith(STRESS_COMM)]
            if not live:
                return
            self.recorded = cand
            # re-check comm on the node right before the signal (PID reuse)
            script = ('sig=$1; shift; for p in "$@"; do c=$(cat /proc/$p/comm 2>/dev/null) || continue; '
                      'case "$c" in stress-ng*) kill -s $sig $p 2>/dev/null && echo $p;; esac; done')
            done = self.node_sh(self.node, script, sig_name, *map(str, live)).split()
            self.note(f"kill_{sig_name.lower()}", {"pids": [int(x) for x in done]})
            t0 = time.time()
            while time.time() - t0 < wait:
                s = self.snap()
                if not any(s["pids"].get(p, {}).get("comm", "").startswith(STRESS_COMM) for p in live):
                    return
                time.sleep(0.5)

    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        self.kill_recorded()
        self.log["epochs"]["stopped"] = time.time()
        if self.proc is not None:
            # a stop during the start may come before stress-ng exists: keep killing any new stress-ng
            # in the target cgroup until the remote command (and so kubectl exec) has ended
            deadline = time.time() + self.a.start_timeout + 15
            while self.proc.poll() is None and time.time() < deadline:
                time.sleep(0.5)
                self.kill_recorded()
            if self.proc.poll() is None:
                self.proc.terminate()
                self.log["warnings"].append("kubectl exec did not return after the kill; terminated")
            self.proc.wait(timeout=10)
            self.log["exec_exit_code"] = self.proc.returncode
        if not self.node or self.pre is None:
            self.log["cleanup"] = {"verified": True, "note": "pre-flight did not finish: nothing was started"}
            return
        verdict = self.verify()
        if not verdict["verified"]:
            # dead-man: stress-ng ends itself at exec + duration + DEADMAN; keep the lock (this
            # process holds it) until then + 10 s, kill by key, and look again (build review 3)
            ep = self.log["epochs"]
            until = (ep.get("exec_issued") or time.time()) + self.a.duration + self.a.deadman + 10
            self.note("cleanup_unverified_waiting_for_deadman", {"until": until, "first_verdict": verdict})
            while time.time() < until:
                time.sleep(min(5, max(0, until - time.time())))
                self.kill_recorded()
            verdict = self.verify()
            verdict["after_deadman_wait"] = True
        self.log["cleanup"] = verdict
        self.note("cleanup_verified" if verdict["verified"] else "cleanup_NOT_verified", verdict)
        if not verdict["cgroup_exists"]:
            self.invalid("target cgroup gone at cleanup (container replaced)")

    def verify(self) -> dict:
        """remove the unique temp dir, then up to 10 s of: kill by recorded PIDs and by key, scan"""
        if self.tmpdir:
            self.daemon_sh(f"rm -rf -- {shlex.quote(self.tmpdir)}", check=False)
        verdict = None
        for _ in range(20):
            self.kill_recorded()
            s = self.snap()
            out = self.daemon_sh(f"[ -e {shlex.quote(self.tmpdir)} ] && echo {shlex.quote(self.tmpdir)}; "
                                 "ls -d /tmp/tmp-stress-ng* /tmp/stress-ng* 2>/dev/null; true", check=False) if self.tmpdir else ""
            tmp_left = [x for x in out.split("\n") if x]
            comms = {p: v.get("comm") for p, v in s["pids"].items()}
            verdict = cleanup_verdict(self.pre["procs"], s["procs"], self.stress_on_nodes(), tmp_left,
                                      s["cgroup_exists"], comms)
            if verdict["verified"]:
                break
            time.sleep(0.5)
        verdict["temp_dir_removed"] = not any(x == self.tmpdir for x in verdict["temp_left"])
        return verdict

    def validity_check(self):
        """decision 2 (ii)+(iii) over the fault window and the pre window (--pre-start: [pre_start, inject_time),
        as export_case.sh; else the equal window before it); for a disk fault also
        decision 4's target check (sda and dm-0 agree)"""
        from provrca_bench.trackb import incident_checks as ic
        ep = self.log["epochs"]
        t0, t1 = ep.get("inject_time"), ep.get("stop_issued") or ep.get("stopped")
        if not (self.a.prom_url and t0 and t1):
            return
        w = t1 - t0
        # inc7 review A9: inside a capture the pre window is the export's, [capture START, inject_time)
        ps = getattr(self.a, "pre_start", None)
        pre = (ps, t0) if ps else (t0 - w, t0)
        try:
            v = ic.probe_validity(self.a.prom_url, self.node, self.log["identity"]["pod"],
                                  {"pre": pre, "fault": (t0, t1)}, self.log["collector_lag"],
                                  container=self.a.container)
        except Exception as e:
            self.invalid(f"validity check failed to run: {e}")
            return
        self.log["validity"] = v
        for r in v["reasons"]:
            self.invalid(f"validity (decision 2): {r}")
        self.note("validity_check", {"valid": v["valid"], "reasons": v["reasons"]})
        if self.a.fault == "disk":
            try:
                dc = ic.probe_devices(self.a.prom_url, t0, t1, self.node, self.log["identity"]["pod"], (t0, t1))
            except Exception as e:
                self.invalid(f"device check failed to run: {e}")
                return
            (self.log["device_check"] or {}).update({"fault": dc})
            for r in dc["reasons"]:
                self.invalid(f"device check (decision 4): {r}")

    def write(self):
        (self.out / "injector.json").write_text(json.dumps(self.log, indent=1, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fault", required=True, choices=sorted(FAULT_TEMPLATE))
    ap.add_argument("--target", required=True)
    ap.add_argument("--duration", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int)
    ap.add_argument("--container", default="server")
    ap.add_argument("--context", default="k3d-trackb")
    ap.add_argument("--templates", default=str(TEMPLATES))
    ap.add_argument("--prom-url")
    ap.add_argument("--start-timeout", type=float, default=10.0)
    ap.add_argument("--poll", type=float, default=15.0)
    ap.add_argument("--deadman", type=int, default=5)
    ap.add_argument("--scrape-settle", type=float, default=20.0, help="wait after the stop before the validity check")
    ap.add_argument("--start-at", type=float, help="exec at this unix time (the nominal inject time), after the preflight")
    ap.add_argument("--pre-start", type=float, help="start of the pre window for the validity check (a capture's START)")
    ap.add_argument("--stress-ng-sha256", default=STRESS_NG_SHA256)
    ap.add_argument("--no-prom", action="store_true", help="tests only: run without the Prometheus checks")
    a = ap.parse_args(argv)

    inj = Injector(a)

    def on_signal(signum, _frame):
        # ignore any further signal first, so a second one cannot land in the finally block
        for sg in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sg, signal.SIG_IGN)
        raise Stop(f"signal {signal.Signals(signum).name}")
    for sg in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sg, on_signal)

    rc = 1
    try:
        inj.preflight()
        if inj.start():
            inj.run_fault()
    except Stop as e:
        inj.invalid(f"stopped early: {e}")
    except Exception as e:
        inj.invalid(f"error: {type(e).__name__}: {e}")
    finally:
        # ignore further signals while cleaning up; the cleanup itself must finish
        for sg in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sg, signal.SIG_IGN)
        try:
            inj.cleanup()
        except Exception as e:
            inj.log["cleanup"] = {"verified": False, "error": f"{type(e).__name__}: {e}"}
            inj.note("cleanup_NOT_verified", inj.log["cleanup"])
        inj.log["epochs"]["end"] = time.time()
        if inj.log["start_check"] and inj.log["start_check"]["passed"]:
            time.sleep(a.scrape_settle)
            inj.validity_check()
        cl = inj.log.get("cleanup") or {}
        inj.log["valid"] = bool(inj.log["start_check"] and inj.log["start_check"]["passed"]
                                and not inj.log["invalid_reasons"] and cl.get("verified"))
        inj.write()
        if inj.node and not cl.get("verified"):
            rc = 2
        elif inj.log["valid"]:
            rc = 0
        print(json.dumps({"out": str(inj.out), "valid": inj.log["valid"], "inject_time": inj.log["epochs"].get("inject_time"),
                          "invalid_reasons": inj.log["invalid_reasons"], "cleanup_verified": cl.get("verified"),
                          "warnings": inj.log["warnings"]}))
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
