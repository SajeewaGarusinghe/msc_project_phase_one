"""G2-T1b (Track B) additions to scripts/g2_hunt.py: the locked Track B table, stress windows from
stress.json, the Envoy access-log join, pre-registration item 4 and K20 (item 6).

Synthetic cases only: the Track B stress captures are judged once, by the real run.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("g2_hunt", REPO / "scripts" / "g2_hunt.py")
g2 = importlib.util.module_from_spec(_spec)
sys.modules["g2_hunt"] = g2  # so the process pool can pickle g2.one (forked workers inherit sys.modules)
_spec.loader.exec_module(g2)

T0 = 1_795_943_000_000_000  # us
OP = "hipstershop.CurrencyService/Convert"
FE, CUR = "frontendservice", "currencyservice"


# ------------------------------------------------------------------ table and lock

@pytest.fixture
def pre_amendment(tmp_path, monkeypatch):
    """Item 4's machinery on a table without the 29 Nov amendment (code 14 inside R1), so its branches
    stay tested; the amended tables make R1 abstain on 14 and item 4 can no longer fire."""
    import hashlib
    raw = json.loads(g2.TRACKB_TABLE.read_text())
    raw["r1_client_generated_extra"] = {}
    t = tmp_path / "pre-amendment-track-b.json"
    t.write_text(json.dumps(raw, indent=2) + "\n")
    lock = tmp_path / "pre.lock"
    lock.write_text(hashlib.sha256(t.read_bytes()).hexdigest() + "\n")
    monkeypatch.setattr(g2, "TRACKB_TABLE", t)
    monkeypatch.setattr(g2, "TRACKB_LOCK", lock)
    monkeypatch.setattr(g2, "LOCK", lock)


def test_amended_table_puts_code_14_outside_r1():
    cfg = g2.load_table("trackb")
    assert cfg.r1_client_generated_extra == {14: "proxy_timeout_possible"}
    assert g2.FROZEN["proxy_timeout_possible"] == "proxy_timeout_possible"



def test_trackb_table_is_the_locked_one():
    cfg = g2.load_table("trackb")
    assert cfg.sha256 == g2.lock_sha(g2.TRACKB_LOCK)
    assert g2.table_for("trackb")[0].name == "track-b.json"
    assert g2.table_for("dev")[0].name == "track-a.json"


def test_a_table_that_differs_from_its_lock_is_refused(tmp_path, monkeypatch):
    bad = tmp_path / "track-b.lock"
    bad.write_text("track-b.json sha256 " + "0" * 64 + " locked ...")
    monkeypatch.setattr(g2, "TRACKB_LOCK", bad)
    with pytest.raises(SystemExit):
        g2.load_table("trackb")


def test_trackb_table_must_also_equal_track_a_lock(tmp_path, monkeypatch):
    bad = tmp_path / "track-a.lock"
    bad.write_text("1" * 64)
    monkeypatch.setattr(g2, "LOCK", bad)
    with pytest.raises(SystemExit, match="track-a.lock"):
        g2.load_table("trackb")


def test_epsilon_and_exclusions_unchanged():
    cfg = g2.load_table("trackb")
    assert cfg.epsilon_us == 0
    assert cfg.grpc_client_generated == {1: "client_cancelled", 4: "client_deadline"}  # 14 is not in it


# ------------------------------------------------------------------ stress windows

def _stress(kind, actions, plan=None):
    return {"plan": {"kind": kind, **(plan or {})},
            "window": {"start": 1000, "end": 2440, "nominal_inject_time": 1720},
            "actions": [{"t": t, "action": a, "details": d} for t, a, d in actions]}


def test_stress_kind():
    assert g2.stress_kind("stress_retries_pertry/1") == "retries_pertry"
    assert g2.stress_kind("clean_baseline/2") == "clean"


def test_window_from_apply_and_delete_actions():
    w = g2.stress_windows(_stress("proxy_timeout", [(1721.0, "hog_applied", None),
                                                   (1722.5, "virtualservice_timeout_applied", None),
                                                   (2440.0, "virtualservice_timeout_deleted", None)]),
                          "proxy_timeout")
    assert len(w) == 1 and w[0]["category"] == g2.CAT_A
    assert (w[0]["from_us"], w[0]["to_us"]) == (1_722_500_000, 2_440_000_000)
    assert "fallback" not in w[0]["source"]


def test_window_falls_back_to_window_json_and_says_so():
    w = g2.stress_windows(_stress("retries", [(1725.0, "envoyfilter_unavailable_applied", None)]), "retries")
    assert w[0]["to_us"] == 2_440_000_000 and "fallback" in w[0]["source"]


def test_client_cancel_window_from_plan():
    w = g2.stress_windows(_stress("client_cancel", [], {"inject_at": 1800, "timeout_until": 2500}), "client_cancel")
    assert (w[0]["from_us"], w[0]["to_us"]) == (1_800_000_000, 2_500_000_000)
    assert w[0]["category"] == g2.CAT_B


def test_restart_windows_per_event_on_the_target():
    s = _stress("restart", [(1750.0, "rollout_restart", {"event": 0}), (1770.0, "ready", {"event": 0}),
                            (1810.0, "delete_pod", {"event": 1}), (1825.0, "ready", {"event": 1})],
                {"target": "productcatalogservice"})
    w = g2.stress_windows(s, "restart")
    assert [(x["from_us"], x["to_us"]) for x in w] == [(1_750_000_000, 1_830_000_000), (1_810_000_000, 1_885_000_000)]
    assert all(x["service"] == "productcatalogservice" and x["category"] == g2.CAT_D for x in w)


def test_retries_pertry_counts_as_category_c():
    assert g2.CATEGORY_OF["retries_pertry"] == g2.CATEGORY_OF["retries"] == g2.CAT_C


def test_clean_capture_has_no_window():
    assert g2.stress_windows(None, "clean") == []


# ------------------------------------------------------------------ item 4

def test_item4_i_ut_is_proxy_timeout():
    assert g2.item4_verdict(True, 1, True, "UT") == (g2.ITEM4_UT, g2.ITEM4_UT)


def test_item4_ii_joined_line_without_ut_is_a_violation():
    v, lab = g2.item4_verdict(True, 1, False, "UF,URX")
    assert v == "VIOLATION" and "(ii)" in lab and "UF,URX" in lab


def test_item4_iii_join_failure_is_a_violation():
    v, lab = g2.item4_verdict(True, 0, False, "")
    assert v == "VIOLATION" and "(iii)" in lab and "join_failure" in lab


def test_item4_iv_narrowing_only_without_any_access_log():
    # review fix 3: not reachable on Track B (no allow_iv): a missing log is an incomplete export
    with pytest.raises(ValueError, match="not reachable on Track B"):
        g2.item4_verdict(False, 0, False, "")
    v, lab = g2.item4_verdict(False, 0, False, "", allow_iv=True)  # T1a-type sets only
    assert v == lab == g2.ITEM4_14_NOLOG
    assert "no access-log artefact" in v and "whole capture" in v
    # a UT marker can only exist with a log; with a log, the narrowing branch is never reached
    for args in [(True, 0, False, ""), (True, 1, False, "-"), (True, 1, True, "UT")]:
        assert g2.item4_verdict(*args)[0] != g2.ITEM4_14_NOLOG


# ------------------------------------------------------------------ a synthetic Track B case, end to end

def _hex(i, tag):
    return f"{i:08x}{tag:08x}"


def _span(sid, parent, svc, meth, op, start, dur, code="0", trace="t"):
    return {"time": str(start // 1_000_000), "traceID": (trace * 32)[:32], "spanID": sid, "parentSpanID": parent,
            "serviceName": svc, "methodName": meth, "operationName": op, "startTimeMillis": str(start // 1000),
            "startTime": str(start), "duration": str(dur), "statusCode": code,
            "sender": {"frontendservice": "frontend"}.get(svc, svc)}


def _iso(us):
    return datetime.fromtimestamp(us / 1e6, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _access(direction, workload, trace, span, start_us, flags="-", details="via_upstream", grpc=0, attempts=1):
    return {"time": _iso(start_us), "pod": workload + "-x", "workload": workload, "kind": "access",
            "direction": direction,
            "access": {"start_time": _iso(start_us), "duration": 5, "response_flags": flags,
                       "response_code_details": details, "grpc_status": grpc, "response_code": 200,
                       "traceparent": f"00-{(trace * 32)[:32]}-{span}-01", "upstream_request_attempt_count": attempts,
                       "path": "/" + OP, "upstream_cluster": ("outbound|7000||currencyservice" if direction == "outbound"
                                                              else "inbound|7000||")}}


# (client dur, server dur, client code, server code, outbound flags, details, attempts): what the case holds
PAIRS = {
    "ut_timeout":      (1000, 5000, "14", "0", "UT", "upstream_response_timeout", 1),  # item 4 (i)
    "code14_no_ut":    (1000, 5000, "14", "0", "UF", "upstream_reset_before_response_started", 1),  # (ii)
    "code14_unjoined": (1000, 5000, "14", "0", None, None, 1),                        # (iii): no line
    "plain_r1_fail":   (1000, 5000, "0", "0", "-", "via_upstream", 1),                 # VIOLATION
    "cancelled":       (1000, 5000, "1", "0", "DC", "downstream_remote_disconnect", 1),  # frozen exclusion
    "r2_conflict":     (5000, 1000, "0", "13", "-", "via_upstream", 1),                # VIOLATION (R2)
    "retried_ok":      (5000, 1000, "0", "0", "-", "via_upstream", 2),                 # retry exposure, compatible
    "uh_with_server":  (5000, 1000, "14", "0", "UH", "no_healthy_upstream", 1),       # K20 non-UT failure
}


def _write_case(root: Path, kind: str = "proxy_timeout", with_log: bool = True, amb: bool = False,
                drop: frozenset = frozenset()) -> Path:
    case = root / "trackb-ob" / f"stress_{kind}" / "1"
    case.mkdir(parents=True)
    rows, acc = [], []
    for i, (name, (cd, sd, cc, sc, fl, det, att)) in enumerate(PAIRS.items()):
        if name in drop:
            continue
        t = T0 + 30_000_000 + i * 1_000_000  # inside the window below
        tr = "abcdef0123456789"[i]
        r, c, s = _hex(i, 1), _hex(i, 2), _hex(i, 3)
        rows += [_span(r, "", FE, "", "frontend", t, 9000, trace=tr),
                 _span(c, r, FE, "Convert", OP, t + 10, cd, cc, trace=tr),
                 _span(s, c, CUR, "Convert", "/" + OP, t + 20, sd, sc, trace=tr)]
        if fl is not None:
            grpc = int(cc) if det != "via_upstream" else int(sc)
            acc.append(_access("outbound", "frontend", tr, c, t + 10, fl, det, grpc, att))
            acc.append(_access("inbound", "currencyservice", tr, c, t + 20, grpc=int(sc)))
    if amb:  # a per-try-timeout retry: two server spans under one client span on a listed route
        t = T0 + 50_000_000
        r, c = _hex(99, 1), _hex(99, 2)
        rows += [_span(r, "", FE, "", "frontend", t, 9000, trace="9"),
                 _span(c, r, FE, "Convert", OP, t + 10, 3000, trace="9"),
                 _span(_hex(99, 3), c, CUR, "Convert", "/" + OP, t + 20, 4000, trace="9"),
                 _span(_hex(99, 4), c, CUR, "Convert", "/" + OP, t + 2000, 900, trace="9")]
        acc.append(_access("outbound", "frontend", "9", c, t + 10, attempts=2))
    # a line with the right traceparent but far away in time: never used
    acc.append(_access("outbound", "frontend", "a", _hex(0, 2), T0 + 900_000_000, "UT", "upstream_response_timeout", 14))
    pd.DataFrame(rows).to_csv(case / "traces.csv", index=False)
    if with_log:
        (case / g2.ACCESS_LOG).write_text("".join(json.dumps(x) + "\n" for x in acc))
    st = {"plan": {"kind": kind, "target": CUR},
          "window": {"start": T0 / 1e6, "end": T0 / 1e6 + 100, "nominal_inject_time": T0 / 1e6 + 20}}
    if kind == "restart":  # one event: restart at +29.5 s, ready at +31 s (narrow window to +36 s)
        st["actions"] = [{"t": T0 / 1e6 + 29.5, "action": "rollout_restart", "details": {"event": 0}},
                         {"t": T0 / 1e6 + 31, "action": "ready", "details": {"event": 0}}]
    else:
        acts = {"proxy_timeout": ("virtualservice_timeout_applied", "virtualservice_timeout_deleted"),
                "retries": ("envoyfilter_unavailable_applied", "envoyfilter_unavailable_deleted"),
                "retries_pertry": ("virtualservice_retries_applied", "virtualservice_retries_deleted")}[kind]
        st["actions"] = [{"t": T0 / 1e6 + 20, "action": acts[0], "details": None},
                         {"t": T0 / 1e6 + 60, "action": acts[1], "details": None}]
    (case / "stress.json").write_text(json.dumps(st))
    return case


def _by_name(res) -> dict:
    L = res["listed"].sort_values("c_start").reset_index(drop=True)
    assert len(L) == len(PAIRS)
    return {n: L.iloc[i] for i, n in enumerate(PAIRS)}


def test_access_log_join_by_traceparent_and_time(tmp_path):
    case = _write_case(tmp_path)
    f = case / g2.ACCESS_LOG
    x = _access("outbound", "frontend", "a", _hex(77, 2), T0)
    x["direction"] = "unknown"
    y = _access("outbound", "frontend", "a", _hex(77, 2), T0)
    y["access"]["traceparent"] = None
    f.write_text(f.read_text() + json.dumps(x) + "\n" + json.dumps(y) + "\n")
    acc = g2.read_access(f, json.loads(g2.SENDER_MAP.read_text()))
    assert acc.attrs["drops"]["direction_unknown"] == 1 and acc.attrs["drops"]["no_traceparent"] == 1
    assert set(acc.service) == {FE, CUR}
    # Envoy-generated: UT (twice: one far away in time), UF, UH; never DC (the client's own cancel)
    assert acc.ut.sum() == 2 and acc.envoy_generated.sum() == 4
    tr = pd.read_csv(case / "traces.csv", dtype=str)
    cl = tr[(tr.methodName == "Convert") & (tr.serviceName == FE)]
    clients = pd.DataFrame({"cid": cl.spanID, "trace": cl.traceID, "svc": cl.serviceName,
                            "c_start": pd.to_numeric(cl.startTime), "c_dur": pd.to_numeric(cl.duration)})
    j = g2.join_access(clients, acc)
    assert len(j) == len(PAIRS) - 1  # code14_unjoined has no line
    assert (j.n_out == 1).all() and (j.n_in == 1).all()
    assert j.n_time_mismatch.sum() == 1  # the far-away UT line is not joined
    assert j.ut.sum() == 1 and j.loc[_hex(0, 2)].ut


def test_case_with_access_log_on_the_amended_table(tmp_path):
    # the 29 Nov amendment: R1 abstains on every client code 14, so item 4 never fires; R1 still fails a
    # plain enclosure break and R2 still catches its conflict
    p = _by_name(g2.one(("trackb", str(_write_case(tmp_path)))))
    for n in ("ut_timeout", "code14_no_ut", "code14_unjoined"):   # server outlasts client: hidden would-be fails
        assert p[n].v_r1 == "excluded:proxy_timeout_possible" and not p[n].item4
    assert p["uh_with_server"].v_r1 == "not_applicable"            # no would-be fail to hide
    assert p["plain_r1_fail"].v_r1 == "VIOLATION" and p["r2_conflict"].v_r2 == "VIOLATION"


def test_case_with_access_log(tmp_path, pre_amendment):
    res = g2.one(("trackb", str(_write_case(tmp_path))))
    p = _by_name(res)
    assert p["ut_timeout"].v_r1 == g2.ITEM4_UT                                     # (i)
    assert p["code14_no_ut"].v_r1 == "VIOLATION" and "(ii)" in p["code14_no_ut"].item4  # (ii)
    assert p["code14_unjoined"].v_r1 == "VIOLATION" and "(iii)" in p["code14_unjoined"].item4  # (iii)
    assert p["plain_r1_fail"].v_r1 == "VIOLATION"  # never a new exclusion
    assert p["cancelled"].v_r1 == "excluded:client_cancelled"
    assert p["r2_conflict"].v_r2 == "VIOLATION"
    assert p["retried_ok"].v_r1 == "compatible" and p["retried_ok"].env_attempts == 2
    assert (res["listed"].stress_cat == g2.CAT_A).all()
    c = res["tb"]["cat"]
    assert c["n_window_listed"] == len(PAIRS)
    assert c["n_mech_listed"] == 3  # proxy-generated code 14: the UT, UF and UH local replies
    assert c["mech_server_ends_after_client"] == 2  # UT and UF pairs: the counter-example shape
    assert c["viol_window"] == 4
    assert sum(c["item4_all"].values()) == 3
    assert res["tb"]["join"]["with_outbound_line"] == len(PAIRS) - 1
    # review fix 4: UT is excused by item 4 (i); UF (VIOLATION) and UH (R1 compatible) were judged
    assert (c["n_mech_judged"], c["n_mech_excused"]) == (2, 1)


def test_k20_reports_ut_apart_and_keeps_the_condition_for_other_codes(tmp_path):
    res = g2.one(("trackb", str(_write_case(tmp_path))))
    rows, agg = g2.trackb_rows([res], [])
    assert agg["k20_ut"] == 1 and agg["k20_ut_server"] == 1       # UT: expected, reported apart
    assert agg["k20_status"] == "FAIL" and agg["k20_fail"] == 2   # UF and UH, each with a server span
    assert sorted(f["generated_by"] for f in agg["k20_fail_rows"]) == [
        "envoy_outbound:UF/upstream_reset_before_response_started", "envoy_outbound:UH/no_healthy_upstream"]
    assert agg["k20_unjoined"] == 1  # code14_unjoined; a found FAIL stands regardless
    cov = pd.DataFrame(rows)
    assert cov.category.str.startswith("K20, UT lines").any()


def test_trackb_case_without_access_log_is_refused_not_narrowed(tmp_path):
    # review fix 3: item 4 (iv) is not reachable on Track B
    with pytest.raises(ValueError, match="export incomplete"):
        g2.one(("trackb", str(_write_case(tmp_path, with_log=False))))


def test_k20_inconclusive_when_a_non_ok_client_span_is_unjoined(tmp_path):
    # review fix 2: no non-UT failure, but one non-OK client span has no outbound line -> not PASS
    res = g2.one(("trackb", str(_write_case(tmp_path / "a", drop=frozenset({"code14_no_ut", "uh_with_server"})))))
    _, agg = g2.trackb_rows([res], [])
    assert agg["k20_fail"] == 0 and agg["k20_unjoined"] == 1
    assert agg["k20_status"] == "inconclusive (1 unjoined non-OK)"
    res = g2.one(("trackb", str(_write_case(tmp_path / "b", drop=frozenset(
        {"code14_no_ut", "uh_with_server", "code14_unjoined"})))))
    _, agg = g2.trackb_rows([res], [])
    assert agg["k20_unjoined"] == 0 and agg["k20_status"].startswith("PASS")


def test_item4_i_needs_every_joined_outbound_line_to_carry_ut(tmp_path, pre_amendment):
    case = _write_case(tmp_path)
    f = case / g2.ACCESS_LOG
    extra = _access("outbound", "frontend", "a", _hex(0, 2), T0 + 30_000_010, "-", "via_upstream", 14)
    f.write_text(f.read_text() + json.dumps(extra) + "\n")
    p = _by_name(g2.one(("trackb", str(case))))
    assert p["ut_timeout"].v_r1 == "VIOLATION" and "(ii)" in p["ut_timeout"].item4


def test_restart_narrow_count_beside_the_preregistered_one(tmp_path):
    res = g2.one(("trackb", str(_write_case(tmp_path, kind="restart"))))
    c = res["tb"]["cat"]
    assert c["category"] == g2.CAT_D
    assert c["n_mech_listed"] == len(PAIRS)       # action .. ready + 60 s: every pair
    assert c["n_restart_narrow_listed"] == 6      # action .. ready + 5 s: client starts at +30..+35 s
    rows, _ = g2.trackb_rows([res], [])
    d = [r for r in rows if r["category"] == g2.CAT_D][0]
    assert d["status"] == "tested" and d["n_listed_pairs"] == len(PAIRS) and "narrow count" in d["note"]


def test_export_incomplete_capture_is_untested(tmp_path):
    rows, _ = g2.trackb_rows([], ["stress_proxy_timeout/1 (export incomplete: no istio-proxy-access.jsonl; case untested)"])
    a = [r for r in rows if r["category"] == g2.CAT_A][0]
    assert a["status"].startswith("untested: export incomplete")


def test_retries_exposure_via_attempt_count_labelled(tmp_path):
    res = g2.one(("trackb", str(_write_case(tmp_path, kind="retries"))))
    c = res["tb"]["cat"]
    assert c["category"] == g2.CAT_C and c["n_attempts_gt1_listed"] == 1
    rows, _ = g2.trackb_rows([res], [])
    cc = [r for r in rows if r["category"] == g2.CAT_C][0]
    assert cc["status"] == "tested" and cc["n_listed_pairs"] == 1
    assert "attempt_count" in cc["note"] and "no AMB_* exposure" in cc["note"]
    assert any(r["category"] == "(c) retries: stress_retries/1" for r in rows)


def test_retries_exposure_via_amb_from_pertry(tmp_path):
    a = g2.one(("trackb", str(_write_case(tmp_path / "a", kind="retries_pertry", amb=True))))
    b = g2.one(("trackb", str(_write_case(tmp_path / "b", kind="retries"))))
    # review fix 1: one request with two attempts is n = 1 (distinct client spans), not 2 server spans
    assert a["tb"]["cat"]["amb_listed_in_window"] == 1
    assert a["tb"]["cat"]["amb_server_spans_listed_in_window"] == 2
    rows, _ = g2.trackb_rows([a, b], [])
    cc = [r for r in rows if r["category"] == g2.CAT_C][0]
    assert cc["n_listed_pairs"] == 1 and "AMB_REUSED_CTX" in cc["note"].split("||")[0]


def test_trackb_rows_and_g2_line(tmp_path, pre_amendment):
    res = g2.one(("trackb", str(_write_case(tmp_path))))
    rows, agg = g2.trackb_rows([res], ["stress_client_cancel/1"])
    cov = pd.DataFrame(rows)
    a = cov[cov.category == g2.CAT_A].iloc[0]
    assert a.status == "tested" and a.n_listed_pairs == 3 and a.violations == 4
    assert (a.n_judged, a.n_excused, a.rule_of_three_judged) == (2, 1, g2.rule3(2))
    b = cov[cov.category == g2.CAT_B].iloc[0]
    assert b.status == "untested: capture missing"
    i4 = cov[cov.category.str.startswith("pre-registered response")].iloc[0]
    assert i4.n_listed_pairs == 1 and i4.violations == 2  # (i) applied once; (ii) and (iii) are violations
    t1a = {"line": "**G2-T1a: PASS (2 of 4 categories tested)**", "passed": True, "k": 2, "m": 4,
           "coverage": pd.DataFrame([
               {"category": "R2 non-OK pairs / Envoy (K20)", "set": "dev", "status": "tested", "n_listed_pairs": 104},
               {"category": "first calls after a restart", "set": "dev", "status": "tested", "n_listed_pairs": 8262},
               {"category": "retries", "set": "dev", "status": "absent", "n_listed_pairs": 0}])}
    line, tab = g2.g2_t1_line(t1a, cov, tb_pass=False, k20=agg["k20_status"], k20_fail=agg["k20_fail"],
                              item4=1, k20_ut=agg["k20_ut"], k20_unjoined=agg["k20_unjoined"],
                              cases_note="cases missing or untested: stress_client_cancel/1 (capture missing)")
    assert line.startswith("**G2-T1 (T1a + T1b): FAIL (2 of 5 categories tested)")
    assert "K20 (reported, not gating) FAIL" in line and "UT reported apart: 1" in line
    assert "item 4 applied to 1" in line and "unjoined non-OK client spans 1" in line
    assert "stress_client_cancel/1 (capture missing)" in line
    # review fix 6: T1a read from its coverage.csv, and the (d) reading stated
    d = tab[tab.category == g2.CAT_D].iloc[0]
    assert "n=8262" in d.T1a and "not counted toward (d)" in d.T1a and not d.tested
    assert "retries — dev: absent n=0" in tab[tab.category == g2.CAT_C].iloc[0].T1a
    plain, _ = g2.g2_t1_line(t1a, cov.assign(status="tested"), tb_pass=True, k20="PASS", k20_fail=0, item4=0)
    assert plain == "**G2-T1 (T1a + T1b): PASS; K20 (reported, not gating) PASS; unjoined non-OK client spans 0**"


def test_read_t1a_refuses_a_stale_report(tmp_path):
    (tmp_path / "report.md").write_text("**G2-T1a: PASS (2 of 4 categories tested)**\n")
    (tmp_path / "coverage.csv").write_text("category,set,status,n_listed_pairs\n")
    assert g2.read_t1a(tmp_path, g2.sha256(tmp_path / "report.md"))["passed"]
    with pytest.raises(SystemExit, match="stale"):
        g2.read_t1a(tmp_path, "0" * 64)


def test_route_drop_check_counts_routes_left(tmp_path):
    cfg = g2.load_table("trackb")
    L = pd.DataFrame({"route": ["frontendservice>currencyservice/Convert"], "v_r1": ["VIOLATION"], "v_r2": ["compatible"]})
    d = {r["rule"]: r for r in g2.route_drop_check(L, cfg.routes, tmp_path)}
    assert d["R1"]["routes_left"] == 10 and d["R2"]["routes_left"] == 11
    # no T1a margins.csv in tmp_path: flagged, not silently NaN
    assert d["R1"]["dev_coverage_left"] == "n/a: T1a margins.csv missing"
    assert str(d["R1"]["dropped"]).startswith("unknown")
    pd.DataFrame([{"set": "dev", "route": f"{k[0]}>{k[1]}/{k[2]}", "r1_applied": 100, "listed_pairs": 100}
                  for k in cfg.routes]).to_csv(tmp_path / "margins.csv", index=False)
    d = {r["rule"]: r for r in g2.route_drop_check(L, cfg.routes, tmp_path)}
    assert d["R1"]["dropped"] is False and d["R1"]["dev_coverage_left"] == round(10 / 11, 4)


def test_route_drop_check_flags_unfrozen_pairs(tmp_path):
    cfg = g2.load_table("trackb")
    L = pd.DataFrame({"route": ["frontendservice>currencyservice/Convert"], "v_r1": ["UNFROZEN_EXCLUSION:x/y"],
                      "v_r2": ["compatible"]})
    d = {r["rule"]: r for r in g2.route_drop_check(L, cfg.routes, tmp_path)}
    assert d["R1"]["unfrozen_pairs"] == 1 and d["R1"]["unfrozen_routes"] == "frontendservice>currencyservice/Convert"


def test_item4_iii_names_a_caller_log_gap_but_stays_a_violation(tmp_path, pre_amendment):
    case = _write_case(tmp_path)
    f = case / g2.ACCESS_LOG
    keep = []
    for line in f.read_text().splitlines():
        x = json.loads(line)
        late = x["access"]["start_time"] < _iso(T0 + 33_500_000)  # the frontend log "starts" after pair 2
        if not (x["direction"] == "outbound" and x["workload"] == "frontend" and late):
            keep.append(line)
    f.write_text("\n".join(keep) + "\n")
    res = g2.one(("trackb", str(case)))
    p = _by_name(res)
    assert p["ut_timeout"].v_r1 == "VIOLATION"  # (iii): unjoined in a capture with a log
    assert "(iii)" in p["ut_timeout"].item4 and "outside the caller sidecar's logged span" in p["ut_timeout"].item4
    fe = [c for c in res["tb"]["access_coverage"] if c["workload"] == "frontend"][0]
    assert fe["starts_late_s"] > 3


def test_main_marks_an_export_incomplete_case_untested_and_names_it_in_the_g2_line(tmp_path, monkeypatch):
    _write_case(tmp_path)                                    # stress_proxy_timeout/1, complete
    _write_case(tmp_path, kind="retries", with_log=False)    # stress_retries/1, export incomplete
    t1a = tmp_path / "t1a"
    t1a.mkdir()
    (t1a / "report.md").write_text("**G2-T1a: PASS (2 of 4 categories tested)**\n")
    (t1a / "coverage.csv").write_text("category,set,status,n_listed_pairs\n")
    out = tmp_path / "out"
    monkeypatch.setattr("sys.argv", ["g2_hunt.py", "--sets", "trackb", "--trackb-root", str(tmp_path / "trackb-ob"),
                                     "--trackb-cases", "stress_proxy_timeout/1,stress_retries/1", "--out", str(out),
                                     "--workers", "1", "--t1a", str(t1a),
                                     "--t1a-report-sha256", g2.sha256(t1a / "report.md")])
    assert g2.main() == 0
    env = json.loads((out / "run.env.json").read_text())
    assert env["trackb_cases_missing"] == ["stress_retries/1 (export incomplete: no istio-proxy-access.jsonl; "
                                           "case untested)"]
    assert env["t1a_report_sha256"] == g2.sha256(t1a / "report.md")
    cov = pd.read_csv(out / "coverage.csv", keep_default_na=False)
    assert cov[cov.category == g2.CAT_C].status.iloc[0].startswith("untested: export incomplete")
    rep = (out / "report.md").read_text()
    line = [x for x in rep.splitlines() if x.startswith("**G2-T1 (T1a + T1b)")][0]
    assert "stress_retries/1 (export incomplete" in line and "non-default case list" in line
    assert "does not gate it" in rep


def _add_spans(case: Path, rows: list[dict]) -> None:
    tr = pd.read_csv(case / "traces.csv", dtype=str, keep_default_na=False)
    pd.concat([tr, pd.DataFrame(rows)], ignore_index=True).to_csv(case / "traces.csv", index=False)


K20_CLEAN = frozenset({"code14_no_ut", "uh_with_server", "code14_unjoined"})


def test_k20_scope_an_export_span_with_a_non_ok_code_does_not_block_pass(tmp_path):
    case = _write_case(tmp_path, drop=K20_CLEAN)
    t = T0 + 40_000_000
    _add_spans(case, [_span(_hex(88, 1), "", FE, "Export", "opentelemetry.proto.collector.trace.v1.TraceService/Export",
                            t, 3000, "14", trace="8")])  # unjoined, non-OK, but not a listed route
    res = g2.one(("trackb", str(case)))
    assert res["tb"]["k20_excluded_nonok"] == 1
    assert res["tb"]["k20_excluded_by"] == {(FE, "Export", 14): 1}
    rows, agg = g2.trackb_rows([res], [])
    assert agg["k20_unjoined"] == 0 and agg["k20_status"].startswith("PASS")
    k = [r for r in rows if r["category"].startswith("K20: ")][0]
    assert "outside the scope" in k["note"] and "'Export', 14" in k["note"]  # reported, not lost


def test_k20_only_non_ok_span_unlisted_leaves_no_phantom_row(tmp_path):
    # clean_baseline/2, 29 Nov 2026: its one non-OK client span was an OTel Export, so the listed K20
    # frame was empty and pandas adopted the in_window Series' index (an all-NaN row; crash in trackb_rows)
    case = _write_case(tmp_path, drop=K20_CLEAN | {"ut_timeout", "cancelled"})
    _add_spans(case, [_span(_hex(88, 1), "", FE, "Export", "opentelemetry.proto.collector.trace.v1.TraceService/Export",
                            T0 + 40_000_000, 3000, "14", trace="8")])
    res = g2.one(("trackb", str(case)))
    assert res["tb"]["k20_excluded_nonok"] == 1
    assert all(isinstance(k[0], str) for k in res["tb"]["k20"]) and sum(res["tb"]["k20"].values()) == 0
    _, agg = g2.trackb_rows([res], [])
    assert agg["k20_status"].startswith("PASS (vacuous")


def test_k20_scope_a_listed_route_unjoined_non_ok_gives_inconclusive(tmp_path):
    case = _write_case(tmp_path, drop=K20_CLEAN)
    t = T0 + 40_000_000
    _add_spans(case, [_span(_hex(89, 1), "", FE, "", "frontend", t, 9000, trace="7"),
                      _span(_hex(89, 2), _hex(89, 1), FE, "Convert", OP, t + 10, 3000, "14", trace="7")])
    res = g2.one(("trackb", str(case)))  # frontend -> currency Convert is listed; no access-log line, no server span
    _, agg = g2.trackb_rows([res], [])
    assert agg["k20_unjoined"] == 1 and agg["k20_excluded"] == 0
    assert agg["k20_status"] == "inconclusive (1 unjoined non-OK)"


def test_k20_scope_requires_the_listed_callee_when_a_server_span_exists(tmp_path):
    case = _write_case(tmp_path, drop=K20_CLEAN)
    t = T0 + 40_000_000  # frontend 'Convert' answered by another service: not the listed route
    _add_spans(case, [_span(_hex(90, 1), "", FE, "", "frontend", t, 9000, trace="6"),
                      _span(_hex(90, 2), _hex(90, 1), FE, "Convert", OP, t + 10, 3000, "14", trace="6"),
                      _span(_hex(90, 3), _hex(90, 2), "shippingservice", "Convert", "/" + OP, t + 20, 900, trace="6")])
    res = g2.one(("trackb", str(case)))
    assert res["tb"]["k20_excluded_by"] == {(FE, "Convert", 14): 1}
