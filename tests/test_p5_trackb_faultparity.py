"""Track B fault-parity fixes (decisions log 2026-11-29, "Disk and socket faults", decisions 2-5):
the scripted stress-ng injector's pure logic, the fault-process check, the RE2 limits reader and the
regenerated Prometheus queries. Offline; the live injector runs are recorded in NOTES.md."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from provrca_bench.trackb import fault_check as fc
from provrca_bench.trackb import inject_stressng as inj
from provrca_bench.trackb import re2_limits

REPO = Path(__file__).resolve().parents[1]
TPL = REPO / "trackb" / "chaos" / "templates"


# ---- injector: stressors from the committed templates ------------------------------------------
def test_stressor_argv_from_templates():
    assert inj.stressor_argv("disk", (TPL / "disk.yaml").read_text()) == ["--hdd", "1", "--hdd-bytes", "128M"]
    assert inj.stressor_argv("socket", (TPL / "socket.yaml").read_text()) == ["--sock", "2"]
    assert inj.stressor_argv("cpu", (TPL / "cpu.yaml").read_text()) == ["--cpu", "2", "--cpu-load", "100"]
    assert inj.stressor_argv("socket", (TPL / "socket.yaml").read_text(), workers=4) == ["--sock", "4"]
    with pytest.raises(ValueError):
        inj.stressor_argv("socket", (TPL / "socket.yaml").read_text(), workers=0)


def test_expected_workers():
    assert inj.expected_workers(["--hdd", "1", "--hdd-bytes", "128M"]) == 1
    assert inj.expected_workers(["--sock", "4"]) == 8          # client + server per instance
    assert inj.expected_workers(["--cpu", "2"]) == 2
    for bad in (["--vm", "1"], ["--sock", "0"], ["--sock"]):
        with pytest.raises(ValueError):
            inj.expected_workers(bad)


SNAP = """btime 1795844080
procs 4143 80268 80269
io 8:0 rbytes=1000 wbytes=2000 rios=1 wios=2 dbytes=0 dios=0
io 252:0 rbytes=1000 wbytes=2000 rios=1 wios=1 dbytes=0 dios=0
usage_usec 123456
stat 4143 (checkoutservic) S 1 4143 4143 0 -1 4194560 1 0 0 0 50 25 0 0 20 0 9 0 1000 1 1
fds 4143 9
cmd 4143 /src/checkoutservice
stat 80268 (stress-ng) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 12700000 1 1
fds 80268 0
cmd 80268 stress-ng --hdd 1 --hdd-bytes 128M
stat 80269 (stress-ng-hdd) R 80268 1 1 0 -1 0 0 0 0 0 30 12 0 0 20 0 1 0 12700050 1 1
fds 80269 0
cmd 80269 stress-ng-hdd [run]
pio 80269 524288 2097152
pio 4143 99999999 99999999
"""
PRE = """btime 1795844080
procs 4143
io 8:0 rbytes=10 wbytes=20 rios=1 wios=2 dbytes=0 dios=0
usage_usec 100
stat 4143 (checkoutservic) S 1 4143 4143 0 -1 4194560 1 0 0 0 50 25 0 0 20 0 9 0 1000 1 1
fds 4143 9
"""


def test_snapshot_parse_and_start_check():
    pre, s = inj.parse_snapshot(PRE), inj.parse_snapshot(SNAP)
    assert s["procs"] == [4143, 80268, 80269] and s["sockfds"] == 9
    assert s["pids"][80269]["cpu_ticks"] == 42 and s["pids"][80269]["start_ticks"] == 12700050
    pids = inj.new_stress_pids(pre["procs"], s)
    assert pids == [80268, 80269]
    parent, workers = inj.split_parent_workers(pids, s)
    assert parent == 80268 and workers == [80269]
    sig = inj.signature("disk", s, workers, 1)
    assert sig["value"] == 524288 + 2097152 and sig["moved"]          # the workers' own bytes only
    chk = inj.start_check(1, pids, parent, workers, sig)
    assert chk["passed"]
    assert inj.start_epoch(12700050, 1795844080) == pytest.approx(1795844080 + 127000.5)
    # fail closed: too few workers, or the signature did not move
    assert not inj.start_check(2, pids, parent, workers, sig)["passed"]
    # app activity cannot pass the start check (build review 4): the app's 9 sockets and ~200 MB of
    # IO are not the workers'
    assert not inj.signature("socket", s, workers, 1)["moved"]
    s2 = inj.parse_snapshot(SNAP.replace("pio 80269 524288 2097152", "pio 80269 1000 1000"))
    assert not inj.signature("disk", s2, workers, 1)["moved"]
    assert not inj.start_check(1, pids, parent, workers, inj.signature("disk", s2, workers, 1))["passed"]
    assert not inj.signature("cpu", s, [], 1)["moved"]                  # no workers, nothing moved


def test_comm_with_spaces_and_parens():
    st = inj.parse_stat("77 (a (b) c) R 1 1 1 0 -1 0 0 0 0 0 7 3 0 0 20 0 1 0 555 1 1")
    assert st["comm"] == "a (b) c" and st["cpu_ticks"] == 10 and st["start_ticks"] == 555


def test_cleanup_verdict():
    ok = inj.cleanup_verdict([4143], [4143], {"n1": [], "n2": []}, [])
    assert ok["verified"]
    # a new app PID is listed, not failed; a stress-ng PID left in the cgroup fails
    v = inj.cleanup_verdict([4143], [4143, 9], {"n1": []}, [], post_comms={9: "node"})
    assert v["verified"] and v["new_non_stress_pids"] == [9]
    assert not inj.cleanup_verdict([4143], [4143, 9], {"n1": []}, [], post_comms={9: "stress-ng-hdd"})["verified"]
    assert not inj.cleanup_verdict([4143], [4143], {"n1": ["9 stress-ng"]}, [])["verified"]
    assert not inj.cleanup_verdict([4143], [4143], {"n1": []}, ["tmp-stress-ng-hdd-1"])["verified"]
    # a replaced container (cgroup gone) is not a leftover, but the run is marked invalid elsewhere
    assert inj.cleanup_verdict([4143], [], {"n1": []}, [], cgroup_exists=False)["verified"]


def test_newest_span_end():
    line = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [
        {"endTimeUnixNano": "1795972086000000000"}, {"endTimeUnixNano": "1795972087500000000"}]}]}]})
    assert inj.newest_span_end(line) == pytest.approx(1795972087.5)
    assert inj.newest_span_end("{}") is None


# ---- decision 3: the fault process ran ------------------------------------------------------
def _sc(spec, inst, recs=1):
    return {"kind": "StressChaos", "spec": spec, "status": {
        "experiment": {"containerRecords": [{"id": f"ob/p{i}/server", "phase": "Injected"} for i in range(recs)]},
        "instances": inst}}


def test_fault_check_stresschaos():
    cpu = {"stressors": {"cpu": {"workers": 2, "load": 100}}}
    ran = {"ob/p/server": {"startTime": "2026-11-29T09:29:41Z", "uid": "44784", "memoryStartTime": "1970-01-01T00:00:00Z"}}
    assert fc.check(_sc(cpu, ran))["result"] == "pass"
    dropped = {"ob/p/server": {"startTime": "1970-01-01T00:00:00Z", "memoryStartTime": "1970-01-01T00:00:00Z"}}
    assert fc.check(_sc({"stressngStressors": "--sock 2"}, dropped))["result"] == "fail"
    assert fc.check(_sc(cpu, dropped))["result"] == "fail"
    assert fc.check(_sc(cpu, {}))["result"] == "fail"
    mem = {"stressors": {"memory": {"workers": 1, "size": "64MB"}}}
    memran = {"ob/p/server": {"startTime": "1970-01-01T00:00:00Z", "memoryStartTime": "2026-11-29T09:36:12Z", "memoryUid": "45056"}}
    assert fc.check(_sc(mem, memran))["result"] == "pass"
    assert fc.check(_sc(mem, ran))["result"] == "fail"


def test_fault_check_network_and_injector():
    net = {"kind": "NetworkChaos", "status": {"conditions": [{"type": "AllInjected", "status": "True"}],
                                              "experiment": {"containerRecords": [{"id": "x", "phase": "Injected", "events": [
                                                  {"operation": "Apply", "type": "Succeeded", "timestamp": "2026-11-29T10:49:59Z"}]}]}}}
    assert fc.check(net)["result"] == "pass"
    net["status"]["conditions"][0]["status"] = "False"
    assert fc.check(net)["result"] == "fail"
    good = {"tool": "inject_stressng", "valid": True, "start_check": {"passed": True}, "invalid_reasons": [],
            "cleanup": {"verified": True}}
    assert fc.check(good)["result"] == "pass"
    # inc7 review R2: validity reasons after a clean start and cleanup are not a fault-process failure
    r = fc.check({**good, "valid": False, "invalid_reasons": ["x"]})
    assert r["result"] == "pass" and r["validity_reasons"] == ["x"] and not r["valid"]
    assert fc.check({**good, "start_check": {"passed": False}})["result"] == "fail"
    assert fc.check({**good, "cleanup": {"verified": False}})["result"] == "fail"
    assert fc.check({k: v for k, v in good.items() if k != "cleanup"})["result"] == "fail"


# ---- decision 4: RE2 limits ---------------------------------------------------------------------
def _case(tmp, name, cpu, mem):
    d = tmp / name
    d.mkdir()
    pd.DataFrame({"time": [1, 2], "a_container-spec-cpu-quota": [cpu, cpu],
                  "a_container-spec-memory-limit-bytes": [mem, mem], "a_cpu": [1, 2]}).to_csv(d / "metrics.csv", index=False)


def test_re2_limits_majority(tmp_path, capsys):
    _case(tmp_path, "re2-ob-0001", 50000, 268435456)
    _case(tmp_path, "re2-ob-0002", 50000, 268435456)
    _case(tmp_path, "re2-ob-0003", 20000, 134217728)
    _case(tmp_path, "re2-ob-0004", 20000, 134217728)         # never read: not in the fixture
    fx = tmp_path / "fx.csv"
    fx.write_text("g0_case_id,source\nre2-ob-0001,a\nre2-ob-0002,b\nre2-ob-0003,c\n")
    re2_limits.main([str(tmp_path), "--csv", str(tmp_path / "t.csv"), "--fixture", str(fx), "--n-cases", "3"])
    out = json.loads(capsys.readouterr().out)
    assert out["n_cases"] == 3
    r = out["services"][0]
    assert (r["cpu_majority"], r["cpu_majority_n"], r["mem_majority"], r["mem_majority_n"]) == ("500m", 2, "256Mi", 2)
    assert r["cpu_counts"] == "500m:2; 200m:1"
    assert pd.read_csv(tmp_path / "t.csv").service.tolist() == ["a"]


def test_manifest_limits_match_recorded_table():
    """patch-per-deployment.yaml carries the RE2 dev majority (decision 4); paymentservice memory is
    the disclosed exception (256Mi harness fix, RE2 128Mi)."""
    import re
    t = pd.read_csv(REPO / "trackb" / "manifests" / "ob" / "re2-dev-limits.csv").set_index("service")
    text = (REPO / "trackb" / "manifests" / "ob" / "patch-per-deployment.yaml").read_text()
    docs = {re.search(r"^  name: (\S+)", d, re.M).group(1): d for d in text.split("\n---\n")}
    for svc in ("checkoutservice", "currencyservice", "emailservice", "paymentservice"):
        cpu, mem = re.search(r"limits: \{cpu: (\S+), memory: (\S+)\}", docs[svc]).groups()
        lim = {"cpu": cpu, "memory": mem}
        assert lim["cpu"] == t.loc[svc, "cpu_majority"]
        assert lim["memory"] == ("256Mi" if svc == "paymentservice" else t.loc[svc, "mem_majority"])


# ---- decision 5: metric definitions -------------------------------------------------------------
def test_queries_mem_and_one_disk_device():
    m = json.loads((REPO / "trackb" / "prometheus" / "queries-metrics.json").read_text())
    s = json.loads((REPO / "trackb" / "prometheus" / "queries-simple.json").read_text())
    assert s["mem"] == m["container-memory-usage-bytes"]
    assert s["diskio"] == m["container-blkio-device-usage-total"]
    for fam, q in m.items():
        if fam.startswith("container-fs-") or "blkio" in fam:
            assert 'device="/dev/sda"' in q["query"], fam
    assert m["container-blkio-device-usage-total"]["query"].endswith(" * 100")
    assert not m["container-fs-writes-bytes-total"]["query"].endswith(" * 100")


def test_re2_limits_reads_exactly_the_36_dev_cases():
    ids = re2_limits.dev_case_ids()
    assert len(ids) == 36 and ids[0] == "re2-ob-0001"
    with pytest.raises(SystemExit):
        re2_limits.dev_case_ids(n=35)


def test_rendered_limits_all_services():
    """the kustomize overlay, rendered offline, gives every service RE2's dev majority (decision 4);
    paymentservice memory is the disclosed 256Mi exception"""
    import shutil
    import subprocess
    if not shutil.which("kubectl"):
        pytest.skip("kubectl not installed")
    out = subprocess.run(["kubectl", "kustomize", str(REPO / "trackb" / "manifests" / "ob")], capture_output=True,
                         text=True, check=True).stdout
    t = pd.read_csv(REPO / "trackb" / "manifests" / "ob" / "re2-dev-limits.csv").set_index("service")
    # the venv has no PyYAML; the system python3 parses the rendered manifest
    r = subprocess.run(["python3", "-c", """import json, sys, yaml
print(json.dumps({d["metadata"]["name"]: [c.get("resources", {}).get("limits", {}) for c in d["spec"]["template"]["spec"]["containers"] if c["name"] in ("server", "redis")]
                  for d in yaml.safe_load_all(sys.stdin) if d and d.get("kind") == "Deployment"}))"""],
                       input=out, capture_output=True, text=True)
    if r.returncode:
        pytest.skip("no PyYAML in the system python3")
    got = {k: (v[0]["cpu"], v[0]["memory"]) for k, v in json.loads(r.stdout).items() if v}
    svc = {"redis-cart": "redis"}
    assert len(got) == 11, got
    for dep, (cpu, mem) in got.items():
        row = t.loc[svc.get(dep, dep)]
        assert cpu == row.cpu_majority, dep
        assert mem == ("256Mi" if dep == "paymentservice" else row.mem_majority), dep


# ---- "Incident validity rules" (decisions log 29 Nov) ----------------------------------------------
from provrca_bench.trackb import incident_checks as ic  # noqa: E402


def test_gate_verdict():
    ok = ic.gate_verdict({"p/server": 0}, {"currencyservice": 10, "paymentservice": 9},
                         {"a": 50 * 2**20}, {"a": 128 * 2**20})
    assert ok["passed"]
    bad = ic.gate_verdict({"p/server": 1}, {"currencyservice": 2035, "paymentservice": 9},
                          {"a": 80 * 2**20, "b": 1.0}, {"a": 128 * 2**20})
    assert not bad["passed"] and len(bad["reasons"]) == 4      # restart, sockets, 62.5 % memory, no limit
    assert not ic.gate_verdict({}, {"currencyservice": 31, "paymentservice": 30}, {}, {})["passed"]
    assert ic.gate_verdict({}, {"currencyservice": 30, "paymentservice": 30}, {}, {})["passed"]


def _times(t0, t1, step):
    out, t = [], t0
    while t < t1:
        out.append(t)
        t += step
    return out


def test_validity_verdict():
    """decision 2 as amended: raw cAdvisor gaps / missing samples are descriptive only; up and lag fail"""
    win = {"pre": (0.0, 720.0), "fault": (720.0, 1440.0)}
    up = {"pre": {"cadvisor": 1.0, "node-exporter": 1.0}, "fault": {"cadvisor": 1.0, "node-exporter": 1.0}}
    lags = [{"t": t, "lag_s": 3.0} for t in _times(0, 1440, 15)]
    assert ic.validity_verdict(win, _times(0, 1440, 15), up, lags)["valid"]
    # 45 s gap and 12 % missing: recorded, never failing
    ts = [t for t in _times(0, 1440, 15) if t not in (30.0, 45.0, 90.0, 150.0, 300.0, 600.0)]
    v = ic.validity_verdict(win, ts, up, lags)
    assert v["valid"] and v["windows"]["pre"]["raw_cadvisor_samples"]["max_gap_s"] == 45.0
    assert v["windows"]["pre"]["raw_cadvisor_samples"]["missing_frac"] == pytest.approx(6 / 48)
    up2 = {**up, "fault": {"cadvisor": 1.0, "node-exporter": 0.0}}
    assert not ic.validity_verdict(win, _times(0, 1440, 15), up2, lags)["valid"]
    one = [dict(x, lag_s=90.0) if x["t"] == 900 else x for x in lags]
    assert ic.validity_verdict(win, _times(0, 1440, 15), up, one)["valid"]
    two = [dict(x, lag_s=90.0) if x["t"] in (900, 915) else x for x in lags]
    assert not ic.validity_verdict(win, _times(0, 1440, 15), up, two)["valid"]


def _metrics(n=1440, nan_rows=(), cols=None):
    import numpy as np
    df = pd.DataFrame({"time": np.arange(n, dtype=float)})
    for svc in cols or ic.OB_SERVICES:
        for fam in ic.VALIDITY_FAMILIES:
            df[f"{svc}_{fam}"] = 1.0
    df.loc[list(nan_rows), "checkoutservice_container-cpu-usage-seconds-total"] = float("nan")
    return df


def test_nan_stats_and_metrics_csv_verdict_boundaries():
    win = {"pre": (0.0, 720.0), "fault": (720.0, 1440.0)}
    st = ic.nan_stats([1.0, float("nan"), float("nan"), 2.0, float("nan")], [0, 1, 2, 3, 4])
    assert st["nan_frac"] == pytest.approx(0.6) and st["longest_nan_run_s"] == 2
    assert ic.metrics_csv_verdict(_metrics(), win)["valid"]
    # 1 % of the 720-row pre window is 7.2 rows: 7 scattered NaN rows pass, 8 fail
    assert ic.metrics_csv_verdict(_metrics(nan_rows=range(0, 700, 100)), win)["valid"]
    v = ic.metrics_csv_verdict(_metrics(nan_rows=list(range(0, 720, 90))), win)
    assert not v["valid"] and "1%" in v["reasons"][0]      # 8 of 720 = 1.11 %
    # exactly 1 %: 72 NaN rows in a 7200-row window pass, 73 fail (runs kept short)
    w2 = {"pre": (0.0, 7200.0)}
    assert ic.metrics_csv_verdict(_metrics(7200, nan_rows=range(0, 7200, 100)), w2)["valid"]
    assert not ic.metrics_csv_verdict(_metrics(7200, nan_rows=list(range(0, 7200, 100)) + [7150]), w2)["valid"]
    # NaN run of 30 s passes, 31 s fails (fault window, 1 s rows; 31 rows = 2.2 % also fails on fraction)
    big = {"fault": (0.0, 7200.0)}
    assert ic.metrics_csv_verdict(_metrics(7200, nan_rows=range(1000, 1030)), big)["valid"]
    v = ic.metrics_csv_verdict(_metrics(7200, nan_rows=range(1000, 1031)), big)
    assert not v["valid"] and v["reasons"] == ["fault: checkoutservice_container-cpu-usage-seconds-total NaN run 31s > 30s"]
    # a missing column is all NaN
    assert not ic.metrics_csv_verdict(_metrics(cols=[x for x in ic.OB_SERVICES if x != "redis"]), win)["valid"]
    # wired into validity_verdict
    up = {"pre": {"cadvisor": 1.0, "node-exporter": 1.0}, "fault": {"cadvisor": 1.0, "node-exporter": 1.0}}
    assert not ic.validity_verdict(win, [], up, [], metrics_df=_metrics(nan_rows=range(100, 140)))["valid"]


def test_inject_verdict_and_fault_check_started():
    assert ic.inject_verdict(100.0, 99.0, 104.9, "x")["valid"]
    v = ic.inject_verdict(100.0, 99.0, 105.5, "x")
    assert not v["valid"] and v["inject_time_int"] == 105
    assert not ic.inject_verdict(100.0, None, None, "x")["valid"]
    cpu = {"stressors": {"cpu": {"workers": 2, "load": 100}}}
    ran = {"ob/p/server": {"startTime": "2026-11-29T09:29:41Z", "uid": "44784"}}
    r = fc.check(_sc(cpu, ran))
    assert r["started"] == pytest.approx(1795944581.0)        # 2026-11-29T09:29:41Z
    mem = {"stressors": {"memory": {"workers": 1, "size": "64MB"}}}
    memran = {"ob/p/server": {"startTime": "1970-01-01T00:00:00Z", "memoryStartTime": "2026-11-29T09:36:12Z", "memoryUid": "1"}}
    assert fc.check(_sc(mem, memran))["started"] == pytest.approx(1795944972.0)
    net = {"kind": "NetworkChaos", "status": {"conditions": [{"type": "AllInjected", "status": "True"}],
           "experiment": {"containerRecords": [{"id": "x", "phase": "Injected", "events": [
               {"operation": "Apply", "type": "Succeeded", "timestamp": "2026-11-29T10:49:59Z"}]}]}}}
    assert fc.check(net)["started"] == pytest.approx(1795949399.0)
    inj_log = {"tool": "inject_stressng", "valid": True, "start_check": {"passed": True}, "invalid_reasons": [],
               "cleanup": {"verified": True},
               "epochs": {"inject_time": 10.5, "exec_issued": 10.0, "nominal": 10.0}}
    r = fc.check(inj_log)
    assert (r["started"], r["issued"]) == (10.5, 10.0)
    assert fc.check({**_sc(cpu, {"ob/p/server": {"startTime": "1970-01-01T00:00:00Z"}})})["started"] is None


def test_device_verdict():
    good = dict(dev_increase={"/dev/sda": 1e6, "/dev/dm-0": 1e6}, sda_series_present=True, blkio_sda=1e6,
                fs_rw_sda=1.02e6, node_8_0="../../devices/pci0000:00/x/block/sda")
    assert ic.device_verdict(**good)["passed"]
    assert ic.device_verdict(**{**good, "target_dev": {"/dev/sda": 6e9, "/dev/dm-0": 6.1e9}})["passed"]
    for bad in ({"sda_series_present": False}, {"dev_increase": {"/dev/sda": 1e6, "/dev/nvme0n1": 5.0}},
                {"fs_rw_sda": 1.2e6}, {"node_8_0": "../block/vda"},
                {"target_dev": {"/dev/sda": 6e9, "/dev/dm-0": 5e9}}, {"target_dev": {"/dev/dm-0": 5e9}}):
        assert not ic.device_verdict(**{**good, **bad})["passed"], bad
    assert ic.device_verdict(**{**good, "blkio_sda": 0.0, "fs_rw_sda": 0.0})["passed"]


def test_liveness_problem():
    assert inj.liveness_problem(None, 5, [1, 2], [1, 2]) is None
    assert inj.liveness_problem(5, 9, [1, 2], [1, 2]) is None
    assert "no CPU progress" in inj.liveness_problem(9, 9, [1, 2], [1, 2])
    assert "exited early" in inj.liveness_problem(5, 9, [1], [1, 2])


LOCK_SCRIPT = r"""
set -e
. "$TRACKB/scripts/lib.sh"
case "$1" in
holder)   cluster_lock; bash "$0" "$2" ;;                          # hold, then run a child
nested)   cluster_lock nested && echo NESTED_OK ;;
plain)    cluster_lock && echo PLAIN_OK ;;
forged)   TRACKB_LOCK_HOLDER="$PPID:1"; cluster_lock nested && echo FORGED_OK ;;
closedfd) exec 8>&-; cluster_lock nested && echo CLOSED_OK ;;
esac
"""


@pytest.mark.parametrize("child,expect_ok", [("nested", True), ("plain", False), ("forged", False),
                                             ("closedfd", False)])
def test_lock_nesting(tmp_path, child, expect_ok):
    """build review 7: only an explicit `cluster_lock nested` with a proven holder reuses the lock;
    a plain call from a holder's descendant is refused"""
    import os
    import subprocess
    sc = tmp_path / "lock.sh"
    sc.write_text(LOCK_SCRIPT)
    env = {**os.environ, "OUT": str(tmp_path / "out"), "TRACKB": str(REPO / "trackb"), "TRACKB_CACHE": str(tmp_path)}
    env.pop("TRACKB_LOCK_HOLDER", None)
    r = subprocess.run(["bash", str(sc), "holder", child], capture_output=True, text=True, env=env, timeout=30)
    ok = any(x in r.stdout for x in ("NESTED_OK", "PLAIN_OK", "FORGED_OK", "CLOSED_OK"))
    assert ok == expect_ok, (r.stdout, r.stderr)


def test_lock_nested_without_holder(tmp_path):
    import os
    import subprocess
    sc = tmp_path / "lock.sh"
    sc.write_text(LOCK_SCRIPT)
    env = {**os.environ, "OUT": str(tmp_path / "out"), "TRACKB": str(REPO / "trackb"), "TRACKB_CACHE": str(tmp_path)}
    env.pop("TRACKB_LOCK_HOLDER", None)
    r = subprocess.run(["bash", str(sc), "nested"], capture_output=True, text=True, env=env, timeout=30)
    assert "NESTED_OK" not in r.stdout and r.returncode == 75


# --- the 4 Dec capture failure: a trap that ends the shell at its first command ----------------
# The first cpu dose probe produced a complete, healthy capture and was still rejected. The cause
# was `_prom_stop`'s `pkill -P`, which returns 1 when the pid has no children -- exactly the state
# capture_incident.sh's EXIT trap finds, because run_capture has already called `_prom_stop` on the
# success path. Under `set -e`, in a trap, that 1 ends the shell at the trap's FIRST command: exit
# status 1, no `.abort`, no stderr, after the raw dir had been echoed. 82 dose-rule tests passed on
# the same commit, because the bug lives in the interaction between `set -e`, a trap and a function
# that is called twice -- nothing a unit test over `_prom_stop` alone would reach. These tests run
# the real functions, lifted from the real files, which is the only level the bug exists at.

def _function_text(path, name):
    """the text of one shell function, from the real file (so the test binds the shipped code)"""
    src = (REPO / path).read_text().splitlines()
    start = next(i for i, l in enumerate(src) if l.startswith(f"{name}()"))
    depth, out = 0, []
    for line in src[start:]:
        out.append(line)
        depth += line.count("{") - line.count("}")
        if depth == 0 and len(out) > 1:
            break
    return "\n".join(out)


def _trap_harness(tmp_path, prom_pf_alive):
    """the real _prom_stop and the real _incident_exit, on a capture that SUCCEEDED"""
    import os
    import subprocess
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "chaos.yaml").write_text("kind: StressChaos\n")
    script = tmp_path / "trap.sh"
    script.write_text(f"""set -euo pipefail
{_function_text("trackb/scripts/lib_capture.sh", "_prom_stop")}
{_function_text("trackb/scripts/capture_incident.sh", "_descendants")}
{_function_text("trackb/scripts/capture_incident.sh", "_incident_exit")}
k() {{ return 0; }}          # no cluster in a test
RAW={raw}
MAIN_PID=$$
INJECTOR=0
pf() {{ sleep 30; }}
pf & PROM_PF=$!
{"" if prom_pf_alive else "_prom_stop   # the success-path call (lib_capture.sh run_capture)"}
trap _incident_exit EXIT
echo "$RAW"                 # the capture's last line: it succeeded
""")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60,
                       env={**os.environ})
    return r, raw


def test_exit_trap_does_not_fail_a_capture_that_succeeded(tmp_path):
    """the regression: _prom_stop has already run, so the trap's call finds no child to pkill.
    The capture must still exit 0 -- this is the exact failure of 2026-12-04."""
    r, raw = _trap_harness(tmp_path, prom_pf_alive=False)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert r.stdout.strip().splitlines()[-1] == str(raw), r.stdout
    assert not (raw / ".abort").exists(), "a successful capture must not be marked aborted"


def test_exit_trap_is_also_clean_when_the_port_forward_is_still_up(tmp_path):
    """the other order (the trap is the first stopper) must behave the same way"""
    r, raw = _trap_harness(tmp_path, prom_pf_alive=True)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert not (raw / ".abort").exists()


def test_prom_stop_is_idempotent_and_never_fails(tmp_path):
    """called twice, three times, or with a pid that never existed: always 0"""
    import subprocess
    script = tmp_path / "ps.sh"
    script.write_text(f"""set -euo pipefail
{_function_text("trackb/scripts/lib_capture.sh", "_prom_stop")}
pf() {{ sleep 30; }}
pf & PROM_PF=$!
_prom_stop; echo "first $?"
_prom_stop; echo "second $?"
PROM_PF=999999; _prom_stop; echo "stranger $?"
PROM_PF=""; _prom_stop; echo "empty $?"
""")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert [l.split()[-1] for l in r.stdout.split()[1::2]] == ["0", "0", "0", "0"], r.stdout


@pytest.mark.parametrize("script", ["export_case.sh", "promq.sh", "smoke_chaos.sh",
                                    "inject_stressng.sh", "mem_semantics_smoke.sh",
                                    "lib_capture.sh"])
def test_no_unguarded_pkill_remains(script):
    """the same pattern in any cleanup path would end that script at its first cleanup command.
    export_case.sh is the dangerous one: dose_probes.sh branches on its exit code (0/3/other)."""
    for i, line in enumerate((REPO / "trackb" / "scripts" / script).read_text().splitlines(), 1):
        if line.lstrip().startswith("#") or "pkill" not in line:
            continue
        after = line.split("pkill", 1)[1].split(";")[0]   # up to the end of the pkill command
        assert "|| true" in after, f"{script}:{i}: unguarded pkill: {line.strip()}"


@pytest.mark.parametrize("state,recorded", [("live", 2), ("missing", 0), ("dead", 1)])
def test_follow_stop_never_fails_and_records_what_it_found(tmp_path, state, recorded):
    """_follow_stop runs in a capture under `set -e`, after the window and before the logs are read:
    it must end every follower, record the outcome, and never be the thing that fails the capture
    (4 Dec: the followers were never killed at all, because $! was the wrapper subshell)"""
    import subprocess
    raw = tmp_path / "raw"
    raw.mkdir()
    script = tmp_path / "fs.sh"
    pids = {"live": 'sleep 40 & echo $! >> "$RAW/.follow-pids"\nsleep 40 & echo $! >> "$RAW/.follow-pids"',
            "missing": "", "dead": 'echo 999999 > "$RAW/.follow-pids"'}[state]
    script.write_text(f"""set -euo pipefail
{_function_text("trackb/scripts/lib_capture.sh", "_follow_stop")}
RAW={raw}
{pids}
_follow_stop "2026-12-05T00:00:00Z"
""")
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    got = json.loads((raw / "followers-stopped.json").read_text())
    assert got == {"recorded": recorded, "streams_left": 0}, got


def test_the_follower_pid_recorded_is_the_stream_not_a_wrapper():
    """`k` is a function; backgrounding it makes $! the subshell, so the recorded pid was never the
    `kubectl logs -f` process and the kill left every stream running. The stream must be started by
    calling kubectl directly."""
    src = (REPO / "trackb" / "scripts" / "lib_capture.sh").read_text()
    block = src[src.index("_follow_all()"):src.index("_follow_stop()")]
    started = [l for l in block.splitlines() if "logs -f" in l and not l.lstrip().startswith("#")]
    assert started, "no follower start line found"
    for line in started:
        assert "kubectl" in line, f"follower started through a shell function: {line.strip()}"
        assert not line.lstrip().startswith("( k "), line
    assert "$!" in block and ".follow-pids" in block
