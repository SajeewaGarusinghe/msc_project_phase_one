"""Dose-rule statistic, RE2 ranges and decision (decisions log 2026-11-29, "Dose-rule probes"),
plus the incident capture scripts' syntax. Offline: no cluster."""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from provrca_bench.trackb import dose_rule as dr

ROOT = Path(__file__).resolve().parents[1]
T = 1_700_000_000
COL = "checkoutservice_container-sockets"


def frame(points: dict[int, float], col=COL) -> pd.DataFrame:
    """rows only at the given offsets from T"""
    return pd.DataFrame({"time": [T + o for o in points], col: list(points.values())})


# ---- the statistic ----------------------------------------------------------------------------

def test_window_boundaries_are_closed_at_60_and_600():
    # pre [T-600, T-60]: -601 and -59 excluded; post [T+60, T+600]: +59 and +601 excluded
    df = frame({-601: 1e6, -600: 1.0, -60: 3.0, -59: 1e6, 0: 1e6, 59: 1e6, 60: 10.0, 600: 20.0, 601: 1e6})
    d = dr.increment_detail(df, T, COL)
    assert d["pre_median"] == 2.0 and d["post_median"] == 15.0
    assert d["pre_n"] == 2 and d["post_n"] == 2
    assert dr.increment(df, T, COL) == 13.0


def test_full_frame_median_difference():
    t = np.arange(T - 720, T + 721)
    v = np.where(t < T, 9.0, 22.0)
    df = pd.DataFrame({"time": t, COL: v})
    assert dr.increment(df, T, COL) == 13.0
    assert dr.increment(df, float(T), COL) == 13.0


def test_nan_rows_dropped():
    df = frame({-600: 1.0, -300: float("nan"), -60: 3.0, 60: float("nan"), 100: 7.0, 600: 9.0})
    d = dr.increment_detail(df, T, COL)
    assert d["pre_median"] == 2.0 and d["post_median"] == 8.0 and d["increment"] == 6.0
    assert d["pre_rows"] == 3 and d["pre_n"] == 2


def test_missing_pre_fault_counts_as_zero():
    df = frame({-600: float("nan"), -60: float("nan"), 60: 5.0, 600: 7.0})
    d = dr.increment_detail(df, T, COL)
    assert d["pre_missing"] and d["pre_median"] == 0.0 and d["increment"] == 6.0
    # no pre rows at all (series appears with the fault)
    d = dr.increment_detail(frame({60: 5.0, 600: 7.0}), T, COL)
    assert d["pre_missing"] and d["increment"] == 6.0


def test_missing_column_is_zero_for_both():
    d = dr.increment_detail(frame({-100: 1.0, 100: 2.0}, col="other"), T, COL)
    assert d["missing_column"] and d["increment"] == 0.0 and d["pre_median"] == 0.0 and d["post_median"] == 0.0


def test_missing_post_is_zero_and_flagged():
    d = dr.increment_detail(frame({-300: 4.0, 300: float("nan")}), T, COL)
    assert d["post_missing"] and not d["pre_missing"] and d["increment"] == -4.0


def test_increment_from_csv_reads_one_column(tmp_path):
    p = tmp_path / "metrics.csv"
    df = frame({-300: 2.0, 300: 5.0})
    df["checkoutservice_container-cpu-usage-seconds-total"] = [1.0, 2.0]
    df.to_csv(p, index=False)
    assert dr.increment(p, T, COL) == 3.0
    assert dr.increment(p, T, "absent_column") == 0.0


# ---- the decision ------------------------------------------------------------------------------

R = {"checkoutservice": (10.0, 20.0), "currencyservice": (100.0, 200.0)}


def res(**by_w):
    """res(w2=(c, u), ...) -> {2: {checkout: c, currency: u}}"""
    return {int(k[1:]): {"checkoutservice": v[0], "currencyservice": v[1]} for k, v in by_w.items()}


def test_decide_keeps_committed_inside_inclusive():
    d = dr.decide(res(w2=(10.0, 200.0)), R, committed=2)
    assert d["status"] == "final" and d["workers"] == 2 and not d["disclose"]


def test_decide_pending_without_committed():
    d = dr.decide({}, R, committed=2)
    assert d["status"] == "pending" and d["next_probe"] == 2


def test_decide_up_stops_at_first_inside():
    d = dr.decide(res(w2=(5.0, 50.0)), R, committed=2)
    assert d["status"] == "pending" and d["direction"] == "up" and d["next_probe"] == 4
    d = dr.decide(res(w2=(5.0, 50.0), w4=(15.0, 150.0)), R, committed=2)
    assert d["status"] == "final" and d["workers"] == 4 and not d["disclose"]
    d = dr.decide(res(w2=(5.0, 50.0), w4=(8.0, 150.0)), R, committed=2)
    assert d["status"] == "pending" and d["next_probe"] == 8
    d = dr.decide(res(w2=(5.0, 50.0), w4=(8.0, 150.0), w8=(12.0, 190.0)), R, committed=2)
    assert d["workers"] == 8 and not d["disclose"]


def test_decide_up_stops_when_a_service_overshoots():
    d = dr.decide(res(w2=(5.0, 50.0), w4=(25.0, 150.0)), R, committed=2)
    assert d["status"] == "final" and d["workers"] == 2 and d["disclose"]


def test_decide_up_exhausted_discloses():
    d = dr.decide(res(w1=(1.0, 1.0), w2=(2.0, 2.0), w4=(4.0, 4.0), w8=(8.0, 8.0)), R, committed=1)
    assert d["status"] == "final" and d["workers"] == 1 and d["disclose"] and d["direction"] == "up"


def test_decide_down():
    d = dr.decide(res(w2=(30.0, 300.0)), R, committed=2)
    assert d["direction"] == "down" and d["next_probe"] == 1
    d = dr.decide(res(w2=(30.0, 300.0), w1=(15.0, 150.0)), R, committed=2)
    assert d["workers"] == 1 and not d["disclose"]
    d = dr.decide(res(w2=(30.0, 300.0), w1=(25.0, 150.0)), R, committed=2)
    assert d["workers"] == 2 and d["disclose"]
    # committed 1 above range: nothing below it on the ladder
    d = dr.decide(res(w1=(30.0, 300.0)), R, committed=1)
    assert d["status"] == "final" and d["workers"] == 1 and d["disclose"]


def test_decide_mixed_probes_every_step_and_takes_smallest():
    d = dr.decide(res(w2=(30.0, 50.0)), R, committed=2)
    assert d["direction"] == "both" and d["next_probe"] == 1
    d = dr.decide(res(w2=(30.0, 50.0), w1=(15.0, 150.0)), R, committed=2)
    assert d["status"] == "pending" and d["next_probe"] == 4
    d = dr.decide(res(w2=(30.0, 50.0), w1=(15.0, 150.0), w4=(15.0, 150.0), w8=(1.0, 1.0)), R, committed=2)
    assert d["workers"] == 1


# ---- K51: the walk's stop bounds what it may claim (fixed 2026-12-13) -----------------

def test_k51_counterexample_a_probed_step_past_an_above_stop_is_reviewed_not_a_verdict():
    """The K51 counterexample itself, from the 7 Dec senior review of K44.

    Up, committed w1 below on both. w2 is inside on checkout and above on currency, so the walk
    stops there. w4 is never probed. w8 is already inside on both -- out-of-order probing, which
    `DOSE_PROBE_OVERRIDE` permits. The old code ranged `inside_steps` over every step, so w8 won
    and the return read *"smallest ladder worker count inside RE2's range on both services"*: false,
    because w4 was never probed and could be smaller and inside. The stop asserts monotonicity and
    w8 contradicts it, so there is no verdict here to give.
    """
    r = res(w1=(5.0, 50.0), w2=(15.0, 999.0), w8=(15.0, 150.0))
    d = dr.decide(r, R, committed=1)
    assert d["status"] == "needs_review"
    assert d["workers"] is None and d["step"] is None and d["next_probe"] is None
    assert d["direction"] == "up" and d["disclose"] is False
    assert d["walked_labels"] == ["w2"] and d["skipped"] == [4, 8] and d["stopped_on"] == "above"
    assert "w8" in d["rule"] and "monotonicity" in d["rule"]
    assert "smallest" not in d["rule"]          # it never claims the minimality it cannot establish


def test_k51_an_above_stop_with_nothing_inside_past_it_still_discloses():
    """The same shape without the contradiction: w8 probed and NOT inside. The walk's conclusion
    stands, so this must not become a review -- the fix has to be narrow."""
    r = res(w1=(5.0, 50.0), w2=(15.0, 999.0), w8=(25.0, 999.0))
    d = dr.decide(r, R, committed=1)
    assert d["status"] == "final" and d["workers"] == 1 and d["disclose"]
    assert d["walked_labels"] == ["w2"] and d["skipped"] == [4, 8]
    assert "w4, w8" in d["rule"] and "monotonicity assumed" in d["rule"]


def test_k51_the_disclose_rule_names_what_it_did_not_probe():
    """`no ladder step inside on both services` is a claim about the whole ladder. When the walk
    stopped early it has only seen a prefix, so the string says up to where, and on what assumption
    the rest rests. With nothing skipped the original wording is unchanged."""
    early = dr.decide(res(w1=(5.0, 50.0), w2=(15.0, 999.0)), R, committed=1)
    assert early["rule"].startswith("no ladder step inside on both services up to w2")
    assert "w4, w8" in early["rule"] and "unprobed" in early["rule"]
    whole = dr.decide(res(w1=(1.0, 1.0), w2=(2.0, 2.0), w4=(4.0, 4.0), w8=(8.0, 8.0)), R, committed=1)
    assert whole["skipped"] == [] and whole["stopped_on"] is None
    assert whole["rule"] == "no ladder step inside on both services: keep the committed dose and disclose"


def test_k51_an_inside_stop_keeps_its_wording_because_minimality_is_not_in_doubt():
    """Stopping ON an inside step skips only LARGER steps, and a larger step cannot be a smaller
    one, so the minimality claim is sound and the wording stays as pre-registered."""
    d = dr.decide(res(w1=(5.0, 50.0), w2=(15.0, 150.0)), R, committed=1)
    assert d["status"] == "final" and d["workers"] == 2 and not d["disclose"]
    assert d["walked_labels"] == ["w2"] and d["skipped"] == [4, 8] and d["stopped_on"] == "inside"
    assert d["rule"] == "smallest ladder worker count inside RE2's range on both services"


def test_k51_a_hole_below_the_stop_is_still_pending():
    """The walk returns `pending` at the first step it has not probed, whatever is probed above it:
    the one thing the old code got right here, kept."""
    d = dr.decide(res(w1=(5.0, 50.0), w8=(15.0, 150.0)), R, committed=1)
    assert d["status"] == "pending" and d["next_probe"] == 2
    assert d["walked_labels"] == [] and d["stopped_on"] is None


def test_k51_every_walking_return_reports_the_walk():
    """`walked`, `skipped` and `stopped_on` are on every return the ladder loop can produce, so a
    decision artefact records what the verdict rests on and not only the verdict."""
    for d in (dr.decide(res(w1=(5.0, 50.0), w8=(15.0, 150.0)), R, committed=1),      # pending
              dr.decide(res(w1=(5.0, 50.0), w2=(15.0, 150.0)), R, committed=1),      # final, inside
              dr.decide(res(w1=(5.0, 50.0), w2=(15.0, 999.0)), R, committed=1),      # final, disclose
              dr.decide(res(w1=(5.0, 50.0), w2=(15.0, 999.0), w8=(15.0, 150.0)),     # needs_review
                        R, committed=1)):
        assert set(("walked", "walked_labels", "skipped", "stopped_on")) <= set(d)
        assert d["walked"] == [int(x[1:]) for x in d["walked_labels"]]


def test_k51_down_and_both_probe_every_step_so_nothing_is_ever_skipped():
    """The stop is an up-direction economy. Down and both have no stop, so the prefix is the whole
    ladder -- which is why the fix cannot move the cpu, disk and socket decisions, all of them
    `both`."""
    down = dr.decide(res(w2=(30.0, 300.0), w1=(15.0, 150.0)), R, committed=2)
    both = dr.decide(res(w2=(30.0, 50.0), w1=(15.0, 150.0), w4=(15.0, 150.0), w8=(1.0, 1.0)),
                     R, committed=2)
    assert down["direction"] == "down" and down["skipped"] == [] and down["stopped_on"] is None
    assert both["direction"] == "both" and both["skipped"] == [] and both["stopped_on"] is None
    assert down["workers"] == 1 and both["workers"] == 1


def test_decide_invalid_twice_vs_pending():
    # R4: a service not yet probed at a step is pending; invalid twice is a done, not-inside step
    d = dr.decide({2: {"checkoutservice": 15.0}}, R, committed=2)
    assert d["status"] == "pending" and d["next_probe"] == 2
    d = dr.decide({2: {"checkoutservice": 15.0}}, R, committed=2, invalid_twice={(2, "currencyservice")})
    assert d["status"] == "needs_review" and d["positions"][2]["currencyservice"] == "invalid_twice"
    # on a ladder step: the walk continues past it
    r = res(w2=(5.0, 50.0))
    d = dr.decide(r, R, committed=2, invalid_twice={(4, "checkoutservice"), (4, "currencyservice")})
    assert d["status"] == "pending" and d["next_probe"] == 8
    r = res(w2=(5.0, 50.0), w8=(15.0, 150.0))
    d = dr.decide(r, R, committed=2, invalid_twice={(4, "checkoutservice"), (4, "currencyservice")})
    assert d["status"] == "final" and d["workers"] == 8
    # one service invalid twice at 4, the other not probed yet: still pending at 4
    d = dr.decide(res(w2=(5.0, 50.0)), R, committed=2, invalid_twice={(4, "checkoutservice")})
    assert d["status"] == "pending" and d["next_probe"] == 4
    # everything invalid twice above: final, keep committed and disclose
    inv = {(w, s) for w in (4, 8) for s in dr.SERVICES}
    d = dr.decide(res(w2=(5.0, 50.0)), R, committed=2, invalid_twice=inv)
    assert d["status"] == "final" and d["workers"] == 2 and d["disclose"]
    assert not dr.inside(float("nan"), 0, 1) and dr.position(math.nan, 0, 1) == "missing"


def test_decide_flags_need_review():
    d = dr.decide(res(w2=(0.0, 50.0)), R, committed=2, flagged={(2, "checkoutservice"): ["post_missing"]})
    assert d["status"] == "needs_review" and d["next_probe"] is None and d["workers"] is None


def test_probe_permitted():
    assert dr.probe_permitted(dr.decide({}, R, committed=2), 2)
    assert not dr.probe_permitted(dr.decide({}, R, committed=2), 4)
    assert not dr.probe_permitted(dr.decide(res(w2=(15.0, 150.0)), R, committed=2), 2)


# ---- templates, probes, RE2 sources ------------------------------------------------------------

@pytest.mark.parametrize("fault", ["cpu", "mem", "disk", "socket"])
def test_committed_matches_templates(fault):
    assert dr.template_workers(fault, (dr.TEMPLATES / f"{fault}.yaml").read_text()) == dr.COMMITTED[fault]


def test_template_fill_and_worker_override():
    t = (dr.TEMPLATES / "cpu.yaml").read_text()
    out = dr.fill_template("cpu", t, "incident-cpu-x", "checkoutservice", "700s", workers=8)
    assert "workers: 8, load: 100" in out and "__" not in out and "duration: 700s" in out
    assert dr.template_workers("cpu", out) == 8
    m = dr.fill_template("mem", (dr.TEMPLATES / "mem.yaml").read_text(), "n", "currencyservice", "700s", workers=4)
    assert 'workers: 4, size: "64MB"' in m
    assert dr.template_workers("delay", (dr.TEMPLATES / "delay.yaml").read_text()) is None
    with pytest.raises(ValueError):
        dr.fill_template("delay", (dr.TEMPLATES / "delay.yaml").read_text(), "n", "t", "700s", workers=2)
    with pytest.raises(ValueError):
        dr.fill_template("cpu", t, "n", "t", "700s", workers=0)


def _probe_case(base: Path, ftype: str, svc: str, w: int, pre: float, post: float, fp="f1", marker=True) -> Path:
    d = base / "dose_probe" / f"{ftype}-{svc}-w{w}" / "1"
    d.mkdir(parents=True)
    t = np.arange(T - 720, T + 721)
    pd.DataFrame({"time": t, f"{svc}_{dr.PRIMARY[ftype]}": np.where(t < T, pre, post),
                  f"{svc}_container-cpu-usage-seconds-total": 1.0}).to_csv(d / "metrics.csv", index=False)
    (d / "inject_time.txt").write_text(str(T))
    (d / "stress.json").write_text(json.dumps({"plan": {"fault": ftype, "target": svc, "workers": w,
                                                         "cluster": {"fingerprint": fp}}}))
    if marker:
        (d / dr.MARKER).write_text(json.dumps({"raw": f"/raw/{ftype}-{svc}-w{w}", "metrics_csv_sha256": "x"}))
    return d


def test_evaluate_probes(tmp_path):
    ranges = {"socket": {s: {"primary": dr.widen({"min": 5.0, "max": 25.0, "cases": {"a": 5.0, "b": 9.0, "c": 25.0}},
                                                 "container-sockets"), "secondary": {}} for s in dr.SERVICES}}
    c1 = _probe_case(tmp_path, "socket", "checkoutservice", 2, 10, 20)
    c2 = _probe_case(tmp_path, "socket", "currencyservice", 2, 10, 30)
    out = dr.evaluate("socket", [c1, c2], ranges)
    assert out["decision"]["status"] == "final" and out["decision"]["workers"] == 2
    assert {p["service"]: p["primary"]["increment"] for p in out["probes"]} == {"checkoutservice": 10.0,
                                                                                "currencyservice": 20.0}
    assert "container-cpu-usage-seconds-total" in out["probes"][0]["secondary"]
    with pytest.raises(SystemExit):
        dr.evaluate("cpu", [c1], ranges)


def test_probe_identity_mismatch(tmp_path):
    c = _probe_case(tmp_path, "socket", "checkoutservice", 2, 1, 2)
    (c / "stress.json").write_text(json.dumps({"plan": {"fault": "socket", "target": "checkoutservice", "workers": 4}}))
    with pytest.raises(SystemExit):
        dr.probe_identity(c)


def test_dev_sources_are_the_24_stress_cases_on_two_services():
    src = dr.dev_sources()
    assert len(src) == 36
    stress = {k: v for k, v in src.items() if v[1] in dr.STRESS_TYPES}
    assert len(stress) == 24
    assert {v[0] for v in stress.values()} == set(dr.SERVICES)


def test_committed_ranges_file_matches_dev_data():
    rf = json.loads(dr.RANGES_FILE.read_text())
    assert rf["committed_workers"] == dr.COMMITTED
    for t in dr.STRESS_TYPES:
        for s in dr.SERVICES:
            e = rf["ranges"][t][s]["primary"]
            assert len(e["cases"]) == 3 and e["min"] == min(e["cases"].values()) and e["max"] == max(e["cases"].values())
            assert e["lo"] == e["min"] - e["delta"] and e["hi"] == e["max"] + e["delta"]
            assert e["delta"] == max(dr.RESOLUTION.get(dr.PRIMARY[t], 0.0), 0.05 * abs(e["median"]))
    assert rf["ranges"]["socket"]["checkoutservice"]["primary"]["lo"] == 12.0
    assert rf["ranges"]["socket"]["checkoutservice"]["primary"]["hi"] == 14.0
    cases = ROOT / "cases" / "clean"
    if not (cases / "re2-ob-0001" / "metrics.csv").exists():
        pytest.skip("RE2 dev cases not present")
    assert dr.re2_ranges(cases) == rf["ranges"]


@pytest.mark.parametrize("script", ["capture_incident.sh", "dose_probes.sh", "lib_capture.sh", "export_case.sh"])
def test_scripts_parse(script):
    subprocess.run(["bash", "-n", str(ROOT / "trackb" / "scripts" / script)], check=True)


# ---- widening (entry amended the same day, before any probe) ------------------------------------

def test_widen_sockets_resolution_dominates():
    w = dr.widen({"min": 13.0, "max": 13.0, "cases": {"a": 13.0, "b": 13.0, "c": 13.0}}, "container-sockets")
    assert w["delta"] == 1.0 and (w["lo"], w["hi"]) == (12.0, 14.0)
    rng = {"checkoutservice": (w["lo"], w["hi"]), "currencyservice": (0.0, 100.0)}
    for x, expect in ((12.0, "inside"), (14.0, "inside"), (11.999, "below"), (14.001, "above")):
        assert dr.decide({2: {"checkoutservice": x, "currencyservice": 50.0}}, rng, committed=2)["positions"][2][
            "checkoutservice"] == expect


def test_widen_five_percent_of_median():
    w = dr.widen({"min": 10.0, "max": 30.0, "cases": {"a": 10.0, "b": 20.0, "c": 30.0}}, "container-cpu-usage-seconds-total")
    assert w["median"] == 20.0 and w["delta"] == pytest.approx(1.0)
    assert (w["lo"], w["hi"]) == pytest.approx((9.0, 31.0))
    # sockets: 5 % of the median wins when larger than the resolution
    w = dr.widen({"min": 30.0, "max": 50.0, "cases": {"a": 30.0, "b": 40.0, "c": 50.0}}, "container-sockets")
    assert w["delta"] == 2.0


def test_evaluate_uses_widened_bounds(tmp_path):
    w = dr.widen({"min": 13.0, "max": 13.0, "cases": {"a": 13.0, "b": 13.0, "c": 13.0}}, "container-sockets")
    ranges = {"socket": {s: {"primary": dict(w), "secondary": {}} for s in dr.SERVICES}}
    c1 = _probe_case(tmp_path, "socket", "checkoutservice", 2, 4, 18)      # +14 = hi
    c2 = _probe_case(tmp_path, "socket", "currencyservice", 2, 4, 16)      # +12 = lo
    d = dr.evaluate("socket", [c1, c2], ranges)["decision"]
    assert d["status"] == "final" and d["workers"] == 2 and d["ranges"]["checkoutservice"] == [12.0, 14.0]


# ---- target restart / OOMKill during the fault ------------------------------------------------

from provrca_bench.trackb import incident_checks as ic  # noqa: E402

T0, T1 = 1000.0, 1700.0


def poll(t, cid="c1", rc=0, pod="p1", uid="u1", last=None):
    return {"t": t, "containers": [{"pod": pod, "uid": uid, "id": cid, "restartCount": rc, "last_terminated": last}]}


def iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def steady(**kw):
    return [poll(t, **kw) for t in range(int(T0) - 20, int(T1) + 61, 5)]


def test_target_steady_is_valid():
    r = ic.target_restart_verdict(steady(), T0, T1)
    assert r["valid"], r


def test_target_restart_in_window_invalid():
    s = steady()
    s = [x if x["t"] < 1300 else poll(x["t"], cid="c2", rc=1, last={"reason": "OOMKilled", "finishedAt": iso(1298)}) for x in s]
    r = ic.target_restart_verdict(s, T0, T1)
    assert not r["valid"] and any("OOMKilled" in x for x in r["reasons"]) and any("restartCount 0 -> 1" in x for x in r["reasons"])


def test_target_restart_count_only_and_pod_replaced():
    s = [x if x["t"] < 1300 else poll(x["t"], rc=1) for x in steady()]
    assert not ic.target_restart_verdict(s, T0, T1)["valid"]
    s = [x if x["t"] < 1300 else poll(x["t"], pod="p2", uid="u2", cid="c9") for x in steady()]
    r = ic.target_restart_verdict(s, T0, T1)
    assert not r["valid"] and "pods changed" in r["reasons"][0]


def test_target_restart_after_fault_valid_but_first_post_poll_counts():
    # restart at 1710 (after t1), seen at the first poll after t1: valid
    s = [x if x["t"] <= T1 else poll(x["t"], cid="c2", rc=1, last={"reason": "OOMKilled", "finishedAt": iso(1702)}) for x in steady()]
    assert ic.target_restart_verdict(s, T0, T1)["valid"]
    # termination at 1698 (inside), first seen after t1: invalid
    s = [x if x["t"] <= T1 else poll(x["t"], cid="c2", rc=1, last={"reason": "OOMKilled", "finishedAt": iso(1698)}) for x in steady()]
    assert not ic.target_restart_verdict(s, T0, T1)["valid"]
    # change after t1 without a lastState: invalid (fail-closed)
    s = [x if x["t"] <= T1 else poll(x["t"], cid="c2", rc=1) for x in steady()]
    assert not ic.target_restart_verdict(s, T0, T1)["valid"]


def test_target_oomkill_before_window_is_not_counted():
    s = steady(rc=1, last={"reason": "OOMKilled", "finishedAt": iso(900)})
    assert ic.target_restart_verdict(s, T0, T1)["valid"]
    # boundaries: finishedAt exactly t0 or t1 is inside
    for f in (T0, T1):
        assert not ic.target_restart_verdict(steady(rc=1, last={"reason": "Error", "finishedAt": iso(f)}), T0, T1)["valid"]


def test_target_fail_closed_on_missing_polls():
    assert not ic.target_restart_verdict([], T0, T1)["valid"]
    s = [x for x in steady() if x["t"] <= 1200]          # polls stop early
    assert "no target poll near the fault end" in ic.target_restart_verdict(s, T0, T1)["reasons"]
    s = [x for x in steady() if x["t"] >= T0 + 40]       # no baseline near the start
    assert not ic.target_restart_verdict(s, T0, T1)["valid"]
    s = steady() + [{"t": 1400.0, "error": "poll failed"}]
    assert not ic.target_restart_verdict(s, T0, T1)["valid"]
    assert not ic.target_restart_verdict([{"t": x["t"], "containers": []} for x in steady()], T0, T1)["valid"]


def test_target_sample_from_pods_json():
    pods = {"items": [
        {"metadata": {"name": "checkoutservice-a", "uid": "u", "labels": {"app": "checkoutservice"}},
         "status": {"containerStatuses": [
             {"name": "server", "containerID": "containerd://x", "restartCount": 1,
              "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": "2026-11-29T18:00:00Z"}}},
             {"name": "istio-proxy", "containerID": "containerd://y", "restartCount": 0, "lastState": {}}]}},
        {"metadata": {"name": "other", "uid": "v", "labels": {"app": "currencyservice"}}, "status": {}}]}
    s = ic.target_sample(pods, "checkoutservice", 5.0)
    assert s == {"t": 5.0, "containers": [{"pod": "checkoutservice-a", "uid": "u", "id": "containerd://x", "restartCount": 1,
                                           "last_terminated": {"reason": "OOMKilled", "finishedAt": "2026-11-29T18:00:00Z"}}]}


def test_target_cli_missing_file_invalid(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        ic.main(["target", "--status", str(tmp_path / "target-status.jsonl"), "--fault", "1", "2"])
    assert e.value.code == 1 and "not polled" in capsys.readouterr().out


# ---- inc7 review: evaluate (markers, fingerprints, flags), probe state, exit codes, OOM, liveness --

def _socket_ranges():
    w = dr.widen({"min": 5.0, "max": 25.0, "cases": {"a": 5.0, "b": 9.0, "c": 25.0}}, "container-sockets")
    return {"socket": {s: {"primary": dict(w), "secondary": {}} for s in dr.SERVICES}}


def test_evaluate_ignores_incomplete_and_refuses_mixed_clusters(tmp_path):
    c1 = _probe_case(tmp_path, "socket", "checkoutservice", 2, 10, 20)
    c2 = _probe_case(tmp_path, "socket", "currencyservice", 2, 10, 30, marker=False)
    out = dr.evaluate("socket", [c1, c2], _socket_ranges())
    assert out["ignored_incomplete"] == [str(c2)] and out["decision"]["status"] == "pending"
    c3 = _probe_case(tmp_path / "b", "socket", "currencyservice", 2, 10, 30, fp="f2")
    with pytest.raises(SystemExit):
        dr.evaluate("socket", [c1, c3], _socket_ranges())
    c4 = _probe_case(tmp_path / "c", "socket", "currencyservice", 2, 10, 30, fp=None)
    with pytest.raises(SystemExit):
        dr.evaluate("socket", [c1, c4], _socket_ranges())


def test_evaluate_flags_missing_column(tmp_path):
    c1 = _probe_case(tmp_path, "socket", "checkoutservice", 2, 10, 20)
    c2 = _probe_case(tmp_path, "socket", "currencyservice", 2, 10, 30)
    df = pd.read_csv(c2 / "metrics.csv").drop(columns=["currencyservice_container-sockets"])
    df.to_csv(c2 / "metrics.csv", index=False)
    d = dr.evaluate("socket", [c1, c2], _socket_ranges())["decision"]
    assert d["status"] == "needs_review" and d["flags"] == {"w2/currencyservice": ["missing_column"]}


def _led(label, stage, rc, raw=None, idx=0):
    return {"label": label, "stage": stage, "rc": rc, "raw": raw, "rerun_index": idx}


def test_probe_state(tmp_path):
    L = "dose_probe/socket-checkoutservice-w2"
    case = tmp_path / "socket-checkoutservice-w2" / "1"
    assert dr.probe_state(L, case, [])["state"] == "todo"
    # preflight refusals are not attempts
    assert dr.probe_state(L, case, [_led(L, "preflight", 75, "/r0")])["state"] == "todo"
    # captured, not exported yet
    st = dr.probe_state(L, case, [_led(L, "capture", 0, "/r1")])
    assert st["state"] == "export_due" and st["raw"] == "/r1"
    led = [_led(L, "capture", 0, "/r1"), _led(L, "export", 3, "/r1")]
    st = dr.probe_state(L, case, led)
    assert st["state"] == "rerun_due" and st["rerun_of"] == "/r1" and st["rerun_index"] == 1
    led2 = led + [_led(L, "capture", 0, "/r2", 1), _led(L, "export", 3, "/r2", 1)]
    assert dr.probe_state(L, case, led2)["state"] == "invalid_twice"
    # export rc 0: complete only with the marker naming that raw (R3)
    ok = led + [_led(L, "capture", 0, "/r2", 1), _led(L, "export", 0, "/r2", 1)]
    assert dr.probe_state(L, case, ok)["state"] == "failed"
    case.mkdir(parents=True)
    (case / dr.MARKER).write_text(json.dumps({"raw": "/other"}))
    assert dr.probe_state(L, case, ok)["state"] == "failed"
    (case / dr.MARKER).write_text(json.dumps({"raw": "/r2"}))
    assert dr.probe_state(L, case, ok)["state"] == "complete"
    # a marker without a ledger rc 0 is not complete
    assert dr.probe_state(L, case, led)["state"] == "rerun_due"
    # a failed attempt (after INJECT) or a failed export -> failed; retry_override resets
    bad = [_led(L, "capture", 1, "/r3")]
    assert dr.probe_state(L, tmp_path / "none", bad)["state"] == "failed"
    assert dr.probe_state(L, tmp_path / "none", [_led(L, "capture", 0, "/r3"), _led(L, "export", 1, "/r3")])["state"] == "failed"
    assert dr.probe_state(L, tmp_path / "none", bad + [_led(L, "retry_override", 0)])["state"] == "todo"
    # other labels do not interfere
    assert dr.probe_state(L, tmp_path / "none", [_led("dose_probe/socket-currencyservice-w2", "capture", 1)])["state"] == "todo"


def test_evaluate_with_ledger_invalid_twice(tmp_path):
    root = tmp_path / "dose_probe"
    c1 = _probe_case(tmp_path, "socket", "checkoutservice", 2, 10, 20)
    L = "dose_probe/socket-currencyservice-w2"
    led = [_led(L, "capture", 0, "/a"), _led(L, "export", 3, "/a"), _led(L, "capture", 0, "/b", 1), _led(L, "export", 3, "/b", 1)]
    d = dr.evaluate("socket", [c1], _socket_ranges(), led, root)["decision"]
    assert d["status"] == "needs_review" and d["invalid_twice"] == [[2, "currencyservice"]]
    d = dr.evaluate("socket", [c1], _socket_ranges(), [], root)["decision"]
    assert d["status"] == "pending" and d["next_probe"] == 2


def test_template_size_hook_default_unchanged():
    t = (dr.TEMPLATES / "mem.yaml").read_text()
    assert dr.fill_template("mem", t, "n", "x", "700s") == dr.fill_template("mem", t, "n", "x", "700s", size=None)
    assert 'size: "128MB"' in dr.fill_template("mem", t, "n", "x", "700s", size="128MB")
    with pytest.raises(ValueError):
        dr.fill_template("cpu", (dr.TEMPLATES / "cpu.yaml").read_text(), "n", "x", "700s", size="64MB")
    with pytest.raises(ValueError):
        dr.fill_template("mem", t, "n", "x", "700s", size="64")


from provrca_bench.trackb import fault_check as fcm  # noqa: E402


def test_injector_exit_code():
    good = {"tool": "inject_stressng", "valid": True, "start_check": {"passed": True}, "invalid_reasons": [],
            "cleanup": {"verified": True}, "epochs": {"inject_time": 1.0}}
    assert fcm.injector_exit_code(good) == 0
    assert fcm.injector_exit_code({**good, "valid": False, "invalid_reasons": ["validity (decision 2): up"]}) == 3
    assert fcm.injector_exit_code({**good, "valid": False, "start_check": {"passed": False},
                                   "invalid_reasons": ["start check failed"]}) == 1
    assert fcm.injector_exit_code({**good, "valid": False, "cleanup": {"verified": False}}) == 1


def test_inject_exit_code():
    assert ic.inject_exit_code(ic.inject_verdict(100.0, 99.0, 104.0, "x"), "pass") == 0
    assert ic.inject_exit_code(ic.inject_verdict(100.0, 99.0, 106.0, "x"), "pass") == 3     # R5: late start
    assert ic.inject_exit_code(ic.inject_verdict(100.0, 99.0, None, "x"), "pass") == 1
    assert ic.inject_exit_code(ic.inject_verdict(100.0, 99.0, 101.0, "x"), "fail") == 1


def test_oom_verdict():
    assert ic.oom_verdict([[(900.0, 0.0), (1100.0, 0.0), (1700.0, 0.0)]], T0, T1)["valid"]
    assert not ic.oom_verdict([[(900.0, 0.0), (1200.0, 1.0)]], T0, T1)["valid"]
    # an increase before the window (baseline) or after it does not count
    assert ic.oom_verdict([[(800.0, 0.0), (950.0, 2.0), (1200.0, 2.0), (1750.0, 3.0)]], T0, T1)["valid"]
    # boundary: a sample exactly at t1 counts, exactly at t0 is the baseline
    assert not ic.oom_verdict([[(T0, 0.0), (T1, 1.0)]], T0, T1)["valid"]
    assert ic.oom_verdict([[(T0, 4.0), (T1, 4.0)]], T0, T1)["valid"]
    # a series appearing in the window with a count > 0
    assert not ic.oom_verdict([[(1300.0, 1.0)]], T0, T1)["valid"]
    # absent series: fail-closed
    assert not ic.oom_verdict([], T0, T1)["valid"]


def _chaos_obj(start="2026-11-29T10:00:00Z", uid="9", injected="True", paused="False"):
    return {"kind": "StressChaos", "spec": {"stressors": {"cpu": {"workers": 2, "load": 100}}},
            "status": {"conditions": [{"type": "AllInjected", "status": injected}, {"type": "Paused", "status": paused}],
                       "instances": {"ob/p/server": {"startTime": start, "uid": uid}},
                       "experiment": {"containerRecords": [{"id": "ob/p/server", "phase": "Injected"}]}}}


def test_chaos_liveness():
    polls = [ic.chaos_sample(_chaos_obj(), t) for t in range(1005, 1700, 15)]
    assert ic.chaos_liveness_verdict(polls, T0, T1)["valid"]
    lost = polls[:20] + [ic.chaos_sample(_chaos_obj(uid="10"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(lost, T0, T1)["valid"]
    gone = polls[:20] + [ic.chaos_sample(_chaos_obj(start="1970-01-01T00:00:00Z"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(gone, T0, T1)["valid"]
    paused = polls[:20] + [ic.chaos_sample(_chaos_obj(paused="True"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(paused, T0, T1)["valid"]
    assert not ic.chaos_liveness_verdict(polls + [{"t": 1400.0, "error": "poll failed"}], T0, T1)["valid"]
    assert not ic.chaos_liveness_verdict([p for p in polls if p["t"] < 1500], T0, T1)["valid"]
    assert not ic.chaos_liveness_verdict([], T0, T1)["valid"]


# ---- the mem size ladder (decisions log 2026-12-04; size-ladder senior review) -------------------
# memStress's `size` is the TOTAL split across workers (measured 4 Dec), so the worker ladder cannot
# reach either RE2 range and mem steps on size instead. These tests pin the amendment's three
# properties: the ladder is a closed set, a step label and its byte value are a bijection, and the
# cpu/disk/socket types are untouched.

MEM_R = {"checkoutservice": (216_040_243.0, 270_183_629.0),
         "currencyservice": (120_912_486.0, 233_629_082.0)}


def mem_res(**by_label):
    """{step: {service: increment}} from kwargs like s64MB=(70e6, 70e6)"""
    return {dr.parse_step("mem", k): dict(zip(dr.SERVICES, v)) for k, v in by_label.items()}


def test_step_labels_round_trip_and_are_canonical():
    for t in dr.STRESS_TYPES:
        for step in dr.LADDERS[t]:
            lab = dr.format_step(t, step)
            assert dr.parse_step(t, lab) == step
            assert lab.startswith("w" if dr.STEP_KIND[t] == "workers" else "s")
    assert dr.format_step("mem", 64_000_000) == "s64MB"
    assert dr.format_step("cpu", 2) == "w2"


@pytest.mark.parametrize("bad", ["s64000KB", "s64MiB", "s64mb", "s0MB", "s064MB", "w2", "64MB", "s1.5GB"])
def test_parse_step_refuses_non_canonical_mem_labels(bad):
    with pytest.raises(ValueError):
        dr.parse_step("mem", bad)


@pytest.mark.parametrize("bad", ["w0", "s64MB", "2", "w-1"])
def test_parse_step_refuses_wrong_form_for_worker_types(bad):
    with pytest.raises(ValueError):
        dr.parse_step("cpu", bad)


def test_committed_mem_dose_is_pinned_to_the_template_in_both_numbers():
    """since the amendment the committed mem dose is TWO numbers; both must match the YAML"""
    t = (dr.TEMPLATES / "mem.yaml").read_text()
    assert dr.template_workers("mem", t) == dr.COMMITTED["mem"] == 1
    assert dr.template_size("mem", t) == dr.LADDERS["mem"][0] == dr.COMMITTED_STEP["mem"]
    assert dr.template_size("cpu", (dr.TEMPLATES / "cpu.yaml").read_text()) is None


def test_format_step_survives_the_round_trip_through_the_rendered_yaml():
    """the byte value must agree with the string Chaos Mesh actually parses, not only with itself"""
    text = (dr.TEMPLATES / "mem.yaml").read_text()
    for step in dr.LADDERS["mem"]:
        size = dr.format_step("mem", step)[1:]
        out = dr.fill_template("mem", text, "n", "checkoutservice", "700s", size=size)
        assert f'size: "{size}"' in out
        assert dr.parse_size(size) == step


def test_on_ladder_is_a_closed_set():
    assert all(dr.on_ladder("mem", s) for s in dr.LADDERS["mem"])
    for off in (100_000_000, 212_000_001, 300_000_000, 64_000_001):
        assert not dr.on_ladder("mem", off)


def test_decide_can_never_return_an_off_ladder_step():
    """the real guarantee behind "no dose outside the ladder": even if an off-ladder probe exists,
    `decide` iterates the ladder, never `results`, so it cannot be selected"""
    results = mem_res(s64MB=(70e6, 70e6))
    results[300_000_000] = dict(zip(dr.SERVICES, (220e6, 220e6)))      # an off-ladder probe, inside
    d = dr.decide(results, MEM_R, dr.COMMITTED_STEP["mem"], ladder=dr.LADDERS["mem"],
                  step_kind="size", ftype="mem")
    assert d["step"] != 300_000_000
    assert d["next_probe"] in dr.LADDERS["mem"]


def test_mem_walk_climbs_the_size_ladder_and_stops_when_inside_on_both():
    below = (70e6, 70e6)                       # the committed 64MB: below on both
    d = dr.decide(mem_res(s64MB=below), MEM_R, dr.COMMITTED_STEP["mem"], ladder=dr.LADDERS["mem"],
                  step_kind="size", ftype="mem")
    assert d["status"] == "pending" and d["next_probe"] == 128_000_000
    assert d["next_probe_label"] == "s128MB" and d["direction"] == "up"
    # 128MB inside on currency only -> keep walking; 212MB inside on both -> stop there
    d = dr.decide(mem_res(s64MB=below, s128MB=(134e6, 134e6), s192MB=(198e6, 198e6),
                          s212MB=(218e6, 218e6)),
                  MEM_R, dr.COMMITTED_STEP["mem"], ladder=dr.LADDERS["mem"],
                  step_kind="size", ftype="mem")
    assert d["status"] == "final" and d["step"] == 212_000_000 and d["step_label"] == "s212MB"
    assert d["workers"] is None                # a size is never reported under the name "workers"
    assert "size" in d["rule"] and "worker count" not in d["rule"]


def test_mem_walk_exhausted_keeps_the_committed_dose_and_discloses():
    d = dr.decide(mem_res(s64MB=(70e6, 70e6), s128MB=(134e6, 134e6), s192MB=(198e6, 198e6),
                          s212MB=(210e6, 210e6)),                     # still below checkoutservice
                  MEM_R, dr.COMMITTED_STEP["mem"], ladder=dr.LADDERS["mem"],
                  step_kind="size", ftype="mem")
    assert d["status"] == "final" and d["step"] == 64_000_000 and d["disclose"] is True


def test_worker_types_keep_their_wording_and_their_workers_key():
    d = dr.decide(res(w2=(15.0, 150.0)), R, committed=2)
    assert d["step"] == d["workers"] == 2 and d["step_label"] == "w2"
    assert d["step_kind"] == "workers"


def _mem_probe_case(base: Path, svc: str, step: int, pre: float, post: float, fp="f1",
                    marker=True, plan_size=True) -> Path:
    """a mem probe export, labelled and planned by SIZE (the step since the 4 Dec amendment)"""
    lab = f"mem-{svc}-{dr.format_step('mem', step)}"
    d = base / "dose_probe" / lab / "1"
    d.mkdir(parents=True)
    t = np.arange(T - 720, T + 721)
    pd.DataFrame({"time": t, f"{svc}_{dr.PRIMARY['mem']}": np.where(t < T, pre, post)}).to_csv(
        d / "metrics.csv", index=False)
    (d / "inject_time.txt").write_text(str(T))
    plan = {"fault": "mem", "target": svc, "workers": 1, "cluster": {"fingerprint": fp}}
    if plan_size:
        plan["size"] = dr.format_step("mem", step)[1:]
        plan["size_bytes"] = step
    (d / "stress.json").write_text(json.dumps({"plan": plan}))
    if marker:
        (d / dr.MARKER).write_text(json.dumps({"raw": f"/raw/{lab}", "metrics_csv_sha256": "x"}))
    return d


def _mem_ranges():
    return {"mem": {s: {"primary": {"lo": MEM_R[s][0], "hi": MEM_R[s][1]}, "secondary": {}}
                    for s in dr.SERVICES}}


def test_evaluate_mem_walks_the_size_ladder_end_to_end(tmp_path):
    """the forgotten-`ladder=` trap: with the worker ladder, `decide` would find no step above
    64,000,000, return a well-formed "keep the committed dose and disclose", and every test that
    passes the ladder explicitly would still pass. Only going through `evaluate` catches it."""
    cs = [_mem_probe_case(tmp_path, s, 64_000_000, 16.7e6, 16.7e6 + 70e6) for s in dr.SERVICES]
    out = dr.evaluate("mem", cs, _mem_ranges())
    assert out["step_kind"] == "size"
    d = out["decision"]
    assert d["status"] == "pending", f"expected a walk up the size ladder, got {d['rule']!r}"
    assert d["next_probe"] == 128_000_000 and d["next_probe_label"] == "s128MB"
    assert d["ladder"] == list(dr.LADDERS["mem"])
    assert out["probes"][0]["step_label"].startswith("s")
    assert out["probes"][0]["workers"] is None


def test_evaluate_mem_refuses_a_capture_with_no_size(tmp_path):
    cs = [_mem_probe_case(tmp_path, s, 64_000_000, 16.7e6, 86.7e6, plan_size=False) for s in dr.SERVICES]
    with pytest.raises(SystemExit, match="no `size`"):
        dr.evaluate("mem", cs, _mem_ranges())


def test_probe_identity_refuses_a_stale_worker_labelled_mem_probe(tmp_path):
    d = tmp_path / "dose_probe" / "mem-checkoutservice-w1" / "1"
    d.mkdir(parents=True)
    with pytest.raises(ValueError, match="4 Dec amendment"):
        dr.probe_identity(d)


def test_ledger_invalid_twice_on_a_size_step(tmp_path):
    lab = "dose_probe/mem-checkoutservice-s192MB"
    (tmp_path / "mem-checkoutservice-s192MB" / "1").mkdir(parents=True)
    ledger = [{"label": lab, "stage": "export", "rc": 3, "raw": "/r1"},
              {"label": lab, "stage": "export", "rc": 3, "raw": "/r2"}]
    assert dr.ledger_invalid_twice("mem", ledger, tmp_path) == {(192_000_000, "checkoutservice")}


def test_ledger_invalid_twice_refuses_a_stale_mem_worker_label(tmp_path):
    """a stale `-w1` mem entry must be refused, not silently skipped: skipping it would drop an
    invalid-twice record and let the walk behave as if the step had never been tried"""
    ledger = [{"label": "dose_probe/mem-checkoutservice-w1", "stage": "export", "rc": 3, "raw": "/r"}]
    with pytest.raises(SystemExit, match="mem steps on size"):
        dr.ledger_invalid_twice("mem", ledger, tmp_path)


def test_ranges_file_records_the_per_type_ladders_without_touching_the_ranges():
    rf = json.loads(dr.RANGES_FILE.read_text())
    assert rf["committed_workers"] == dr.COMMITTED           # unchanged meaning and values
    assert rf["ladder"] == list(dr.LADDER)
    assert rf["step_kind"] == dr.STEP_KIND
    assert rf["committed_step"] == dr.COMMITTED_STEP
    assert rf["ladders"] == {t: list(dr.LADDERS[t]) for t in dr.STRESS_TYPES}


# ---- the shell/module contract: labels, globs and ladders live in one place ---------------------

def _step_cli(*args) -> str:
    import sys as _sys
    r = subprocess.run([_sys.executable, "-m", "provrca_bench.trackb.dose_rule", "step", *args],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_step_glob_matches_only_its_own_types_probe_dirs(tmp_path):
    """`dose_probes.sh` used to glob `$TYPE-*-w*/1`. With mem stepping on size that glob matches
    nothing, so every finished mem probe would be invisible to the decision and the campaign would
    sit at "pending" forever with no error. The glob now comes from the module."""
    for name in ("mem-checkoutservice-s64MB", "mem-currencyservice-s212MB",
                 "cpu-checkoutservice-w2", "socket-currencyservice-w4"):
        (tmp_path / name / "1").mkdir(parents=True)
    for ftype, expected in (("mem", {"mem-checkoutservice-s64MB", "mem-currencyservice-s212MB"}),
                            ("cpu", {"cpu-checkoutservice-w2"}),
                            ("socket", {"socket-currencyservice-w4"})):
        g = _step_cli("--type", ftype, "--glob")
        found = {p.parent.name for p in tmp_path.glob(f"{g}/1")}
        assert found == expected, f"{ftype}: glob {g!r} found {found}"


def test_dose_probes_sh_spells_no_step_label_itself():
    """every label, glob and ladder must come from `dose_rule step`, so the shell and the module
    cannot drift apart (the `-w` glob above is what happens when they do)"""
    src = (ROOT / "trackb" / "scripts" / "dose_probes.sh").read_text()
    body = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    for bad in ("-w$W", "-w*", "1|2|4|8"):
        assert bad not in body, f"dose_probes.sh still spells {bad!r} itself"


def test_capture_incident_sh_refuses_an_off_ladder_size():
    """the hand-run hole: the form was validated, the ladder was not, so a hand-run capture could
    put an off-ladder dose into the probe tree"""
    src = (ROOT / "trackb" / "scripts" / "capture_incident.sh").read_text()
    assert "dose_rule step --type mem --check" in src


@pytest.mark.parametrize("ftype,flag", [("mem", "--parse-size"), ("cpu", "--parse-size")])
def test_step_cli_refuses_the_wrong_step_kind(ftype, flag):
    import sys as _sys
    r = subprocess.run([_sys.executable, "-m", "provrca_bench.trackb.dose_rule", "step",
                        "--type", ftype, flag, "64MB"], capture_output=True, text=True, cwd=ROOT)
    assert (r.returncode == 0) == (ftype == "mem")


def test_step_cli_check_refuses_an_off_ladder_dose():
    import sys as _sys
    r = subprocess.run([_sys.executable, "-m", "provrca_bench.trackb.dose_rule", "step",
                        "--type", "mem", "--check", "300MB"], capture_output=True, text=True, cwd=ROOT)
    assert r.returncode != 0 and "not on the mem ladder" in r.stderr


# ---- K43: the shell must actually expand the glob the module hands it --------------------------
# test_step_glob_matches_only_its_own_types_probe_dirs above guards the same hazard and MISSES it:
# it asserts on `tmp_path.glob(f"{g}/1")`, i.e. PYTHON's expansion of the module's pattern, so it
# passed throughout the campaign while the shell found nothing. These two test what BASH does with
# that pattern, by running the shipped functions out of `dose_probes.sh`.

import sys  # noqa: E402

DOSE_PROBES_SH = ROOT / "trackb" / "scripts" / "dose_probes.sh"


def _shipped_function(name: str) -> str:
    """the text of one function of dose_probes.sh as shipped, so these tests exercise the real line
    rather than a copy that can drift from it"""
    import re
    src = DOSE_PROBES_SH.read_text()
    m = re.search(rf"^{name}\(\) \{{.*?\}}\s*$", src, re.M | re.S)
    assert m, f"{name}() not found in {DOSE_PROBES_SH.name} -- renamed? update this test with it"
    body = m.group(0)
    assert "--glob" in body or name != "cases_of_type", \
        "cases_of_type no longer asks the module for its glob; the shell must spell none itself"
    r = subprocess.run(["bash", "-n"], input=body, capture_output=True, text=True)
    assert r.returncode == 0, f"{name}() does not parse: {r.stderr}"
    return body


def _run_shell(program: str, cwd=None):
    return subprocess.run(["bash", "-c", program], capture_output=True, text=True, cwd=cwd or ROOT)


def _probe_tree(root):
    """one complete probe per type, plus two INCOMPLETE dirs that sort LAST within their type, so a
    function whose last command is the marker test is caught returning non-zero (K43's second half)"""
    complete = {"cpu": {"cpu-checkoutservice-w2", "cpu-currencyservice-w2"},
                "mem": {"mem-checkoutservice-s64MB"},
                "disk": {"disk-currencyservice-w1"},
                "socket": {"socket-checkoutservice-w2"}}
    incomplete = {"cpu-currencyservice-w8", "socket-currencyservice-w8"}
    for name in {n for v in complete.values() for n in v} | incomplete:
        (root / name / "1").mkdir(parents=True)
        if name not in incomplete:
            (root / name / "1" / ".export_complete").touch()
    return complete


@pytest.mark.parametrize("ftype", ["cpu", "mem", "disk", "socket"])
def test_cases_of_type_expands_the_glob_in_the_shell(tmp_path, ftype):
    """K43. `for c in "$PD/$g"/1` put the `*` inside double quotes, so bash never treated the word
    as a pattern (nullglob cannot help: it applies to patterns, and this was not one). The loop ran
    once over a literal path that cannot exist, so every exported probe was invisible to the
    decision, for every type, with exit 0 and no error. The `$PD` here contains a SPACE, because
    that is what rules out the fully unquoted `$PD/$g/1`."""
    pd = tmp_path / "probe root"            # the space is deliberate
    pd.mkdir()
    complete = _probe_tree(pd)
    prog = "\n".join([
        "set -euo pipefail",                # the real driver's options (lib.sh:2)
        f'TYPE={ftype}', f'PD="{pd}"',
        f'DR=({sys.executable} -m provrca_bench.trackb.dose_rule)',
        _shipped_function("cases_of_type"),
        "cases_of_type",
    ])
    r = _run_shell(prog)
    found = {Path(ln).parent.name for ln in r.stdout.splitlines() if ln.strip()}
    assert found == complete[ftype], (
        f"{ftype}: the shell found {found or 'nothing'}, expected {complete[ftype]}\n{r.stderr}")
    assert r.returncode == 0, (                     # asserted second: the set says more than the rc
        f"cases_of_type returned {r.returncode}; its last command is the marker test, so it needs an "
        f"explicit `return 0` or an incomplete probe dir sorting last makes it fail\n{r.stderr}")


def test_decision_reaches_decide_with_the_cases_the_shell_found(tmp_path):
    """the other half of the path from marker files to a decision: `decision()` wires cases_of_type
    into `decide` through `mapfile` and `"${CS[@]}"` (dose_probes.sh:64). With K43 that wiring
    carried an empty array and `decide` answered "no probes yet" -- pending, next = the committed
    step -- which is why the driver could never advance along the ladder."""
    pd = tmp_path / "probe root"; pd.mkdir()
    _probe_tree(pd)
    ledger = pd / "attempts.jsonl"; ledger.touch()
    prog = "\n".join([
        "set -euo pipefail",
        'TYPE=cpu', f'PD="{pd}"', f'LEDGER="{ledger}"',
        f'DR=({sys.executable} -m provrca_bench.trackb.dose_rule)',
        _shipped_function("cases_of_type"),
        _shipped_function("decision"),
        "decision",
    ])
    r = _run_shell(prog)
    # the fixture's case dirs hold no metrics, so `decide` must FAIL trying to read them -- which is
    # itself the proof that the cases reached it. Silence with a "no probes yet" answer is the bug.
    assert "probe root" in (r.stderr + r.stdout), (
        "decision() reached `decide` with no case paths at all: the mapfile/\"${CS[@]}\" wiring is "
        f"broken, which is K43's signature\nrc={r.returncode}\n{r.stdout[:400]}\n{r.stderr[:400]}")


# ---- the decided dose, before increment 7 (14 Dec) ----------------------------------------------
# The campaign's DECIDED step is not its committed step. Three types agree; mem does not, and the
# capture script defaulted to the committed one, so an increment-7 mem incident would have run at
# 64MB with nothing in the record saying which dose it was.

@pytest.mark.parametrize("fault,step", [("cpu", 2), ("disk", 1), ("socket", 2), ("mem", 212_000_000)])
def test_decided_step_is_the_campaigns_decision(fault, step):
    assert dr.decided_step(fault) == step
    out = subprocess.run([sys.executable, "-m", "provrca_bench.trackb.dose_rule",
                          "step", "--type", fault, "--decided"], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == str(step), out


def test_the_committed_step_is_left_alone():
    """`committed` is the pre-probe dose and the walk's base in every campaign artefact. Overwriting
    it with the decision would have made the dose campaign's own record unreadable."""
    assert dr.COMMITTED_STEP["mem"] == 64_000_000
    assert dr.decided_step("mem") != dr.COMMITTED_STEP["mem"]
    for t in ("cpu", "disk", "socket"):
        assert dr.decided_step(t) == dr.COMMITTED_STEP[t]


@pytest.mark.parametrize("fault", ["cpu", "mem", "disk", "socket"])
def test_every_decided_step_is_on_its_own_ladder(fault):
    assert dr.on_ladder(fault, dr.decided_step(fault))


def test_every_decided_step_has_its_decision_recorded():
    assert set(dr.DECIDED_SOURCE) == set(dr.DECIDED_STEP)
    for t, src in dr.DECIDED_SOURCE.items():
        assert "decisions log" in src and "09-results/p5/" in src, (t, src)


def test_the_ranges_file_carries_the_decision_beside_the_commitment():
    d = json.loads((dr.TEMPLATES.parent / "re2-dev-dose-ranges.json").read_text())
    assert d["decided_step"] == {k: int(v) for k, v in dr.DECIDED_STEP.items()}
    assert d["committed_step"]["mem"] == 64000000
    assert set(d["decided_source"]) == set(dr.DECIDED_STEP)


def test_dose_probes_always_passes_its_step_so_the_new_default_cannot_reach_a_probe():
    """The capture script now defaults to the decided step. A probe must never take that default:
    its step comes from the decision (inc7 review A4), and dose_probes.sh passes it explicitly."""
    s = (ROOT / "trackb" / "scripts" / "dose_probes.sh").read_text()
    assert 'STEP_OPT=(--size "$WLAB_PLAIN")' in s and 'STEP_OPT=(--workers "$W")' in s
    calls = [l for l in s.splitlines() if '"$S/capture_incident.sh"' in l
             and not l.lstrip().startswith("#")]
    assert calls, "dose_probes.sh no longer calls capture_incident.sh: this test must be updated"
    for line in calls:
        assert '"${STEP_OPT[@]}"' in line, line


def test_the_capture_script_defaults_to_the_decided_dose_and_records_where_it_came_from():
    s = (ROOT / "trackb" / "scripts" / "capture_incident.sh").read_text()
    assert "--decided" in s and '"dose_source": "$DOSE_SOURCE"' in s
    # the template fill must receive the effective size, or the template's own 64MB would run
    assert '${SIZE_FILL:+--size "$SIZE_FILL"}' in s
    assert 'SIZE_EFFECTIVE=$(if [ -n "$SIZE" ]' in s and 'else echo "$SIZE_DECIDED"' in s
    # and a worker type whose template disagrees with its decision must refuse, not pick one
    assert "refusing rather than silently running one of them" in s


# ---- NetworkChaos liveness (14 Dec; increment 7 incident 05 halted on this) ----------------------
# status.instances is shaped by the kind of chaos that wrote it: StressChaos records a dict per
# instance (the stress-ng process), NetworkChaos an int (the injection generation -- there is no
# process, the fault is a tc qdisc in the pod's netns). chaos_sample assumed the dict, so every
# NetworkChaos poll raised AttributeError; because the poller writes {"error": "poll failed"} on any
# failure, all 46 polls of incident 05 were recorded as failures and the capture was refused as
# invalid by a liveness check that had never actually run. Ten of increment 7's thirty incidents --
# every delay and every loss -- would have been blocked the same way.

def _netchaos_obj(generation=1, injected="True", paused="False", pod="ob/checkoutservice-7f95d6c9b5-4zhcq"):
    """a NetworkChaos object shaped as chaos-mesh 2.8.8 writes it (from incident 05's own status)"""
    return {"kind": "NetworkChaos", "apiVersion": "chaos-mesh.org/v1alpha1",
            "spec": {"action": "delay", "duration": "700s", "mode": "all", "direction": "to"},
            "status": {"conditions": [{"type": "Selected", "status": "True"},
                                      {"type": "AllInjected", "status": injected},
                                      {"type": "AllRecovered", "status": "False"},
                                      {"type": "Paused", "status": paused}],
                       "instances": {pod: generation},
                       "experiment": {"containerRecords": [
                           {"id": pod, "phase": "Injected", "selectorKey": ".", "injectedCount": 1,
                            "recoveredCount": 0,
                            "events": [{"operation": "Apply", "type": "Succeeded",
                                        "timestamp": "2026-12-14T11:15:46Z"}]},
                           {"id": "ob/frontend-76ccd9b766-jrhf4", "phase": "Injected",
                            "selectorKey": ".Target", "injectedCount": 1, "recoveredCount": 0,
                            "events": [{"operation": "Apply", "type": "Succeeded",
                                        "timestamp": "2026-12-14T11:15:46Z"}]}]}}}


def test_instance_identity_keeps_whatever_the_kind_wrote():
    assert ic.instance_identity({"startTime": "2026-12-14T08:14:06Z", "uid": "306124",
                                 "memoryStartTime": "1970-01-01T00:00:00Z"}) == \
        ["2026-12-14T08:14:06Z", "306124", "1970-01-01T00:00:00Z", None]
    assert ic.instance_identity(1) == [1]          # NetworkChaos: the injection generation
    assert ic.instance_identity("x") == ["x"]      # anything else is kept, not interpreted


def test_a_network_chaos_poll_does_not_raise():
    """the defect itself: chaos_sample used to raise AttributeError on an int instance value"""
    p = ic.chaos_sample(_netchaos_obj(), 1005.0)
    assert p["ids"] == [["ob/checkoutservice-7f95d6c9b5-4zhcq", 1]]
    assert p["all_injected"] == "True" and p["paused"] == "False"
    assert "error" not in p


def test_a_live_network_chaos_incident_is_valid():
    polls = [ic.chaos_sample(_netchaos_obj(), t) for t in range(1005, 1700, 15)]
    v = ic.chaos_liveness_verdict(polls, T0, T1)
    assert v["valid"], v["reasons"]
    assert v["polls"] == len(polls)


def test_a_reinjected_network_chaos_is_still_caught():
    """fail-closed survives the fix: a changed generation is a changed fault"""
    polls = [ic.chaos_sample(_netchaos_obj(), t) for t in range(1005, 1700, 15)]
    moved = polls[:20] + [ic.chaos_sample(_netchaos_obj(generation=2), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(moved, T0, T1)["valid"]
    gone = polls[:20] + [ic.chaos_sample(_netchaos_obj(injected="False"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(gone, T0, T1)["valid"]
    paused = polls[:20] + [ic.chaos_sample(_netchaos_obj(paused="True"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(paused, T0, T1)["valid"]
    repod = polls[:20] + [ic.chaos_sample(_netchaos_obj(pod="ob/checkoutservice-other"), 1310.0)] + polls[21:]
    assert not ic.chaos_liveness_verdict(repod, T0, T1)["valid"]


def test_stress_chaos_liveness_is_unchanged_by_the_fix():
    """the StressChaos identity is still the process, not just its presence"""
    polls = [ic.chaos_sample(_chaos_obj(), t) for t in range(1005, 1700, 15)]
    assert ic.chaos_liveness_verdict(polls, T0, T1)["valid"]
    assert polls[0]["ids"] == [["ob/p/server", "2026-11-29T10:00:00Z", "9", None, None]]


def test_a_malformed_instances_block_does_not_raise():
    obj = _netchaos_obj(); obj["status"]["instances"] = ["not", "a", "mapping"]
    p = ic.chaos_sample(obj, 1005.0)
    assert p["ids"] == []


def test_both_pollers_record_why_a_poll_failed():
    """46 reasonless failures cost an hour of captures; the reason now has somewhere to go"""
    s = (ROOT / "trackb/scripts/capture_incident.sh").read_text()
    for sample in ("chaos-sample", "target-sample"):
        line = next(l for l in s.splitlines() if f"incident_checks {sample}" in l)
        assert '2>>"$RAW/poll-errors.log"' in line, line
        assert "2>/dev/null" not in line.split("incident_checks")[1], line
