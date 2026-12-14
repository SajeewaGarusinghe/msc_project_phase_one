"""P5 increment 6 offline tests: ``trackb.live_reader`` and the G1-T4 pre-conversion equivalence
check, on a tiny synthetic OTLP/JSON file. The converted side is made the way ``export_case.sh``
makes it (``RCAEval.convert.otlp`` then ``trackb.add_sender``); the test may import those, the
reader may not (review change 7). The reader is an independent implementation of a shared
specification (RCAEval's converter definitions); these tests cover parsing and conversion, not the
specification's losses.

Post-build review (increments 5-6) points 4-6: the full judged record is compared; statusCode
negative controls; raw-field diagnostics; R2_STATUS_CONFLICT, OK_STATUS with non-zero codes and
client codes 1, 4 and 14; the legacy ``instrumentationLibrarySpans`` form.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pandas as pd
import pytest

from provrca_bench.trackb import live_reader as lr

TRACE = "AB" * 16


def _s(key, **v):
    return {"key": key, "value": v}


def _res(service, sender, spans):
    a = [_s("service.name", stringValue=service)]
    if sender is not None:
        a.append(_s("provrca.sender", stringValue=sender))
    return {"resource": {"attributes": a}, "scopeSpans": [{"scope": {"name": "t"}, "spans": spans}]}


def _span(sid, parent, name, kind, t0, t1, attrs=(), status=None):
    sp = {"traceId": TRACE, "spanId": sid, "name": name, "kind": kind,
          "startTimeUnixNano": t0, "endTimeUnixNano": t1, "attributes": list(attrs)}
    if parent:
        sp["parentSpanId"] = parent
    if status is not None:
        sp["status"] = status
    return sp


def _grpc(method, code):
    return [_s("rpc.method", stringValue=method), _s("rpc.grpc.status_code", intValue=code)]


C1, S1 = "0A0000000000000A", "0B0000000000000B"   # frontend -> checkout PlaceOrder (enclosed)
C2, S2 = "0C0000000000000C", "0D0000000000000D"   # frontend -> currency Convert (server too long)
ROOT, HTTP, ATK = "0E0000000000000E", "0F0000000000000F", "1000000000000010"


def _stream():
    fe = _res("frontendservice", "frontend", [
        _span(ROOT, "", "GET /cart", 2, "1000000000000", "1000100000999"),
        _span(C1, ROOT, "hipstershop.CheckoutService/PlaceOrder", 3, "1000000100000",
              "1000050000000", _grpc("PlaceOrder", "0")),
        _span(C2, ROOT, "hipstershop.CurrencyService/Convert", 3, 1000000200000, 1000000300000,
              _grpc("Convert", 0)),
        # an HTTP span: status ERROR, no gRPC code -> its HTTP code; sub-microsecond -> floor
        _span(HTTP, ROOT, "GET /x", 3, "1000000000000", "1000000000999",
              [_s("http.response.status_code", intValue="503")], status={"code": 2}),
    ])
    co = _res("checkoutservice", "checkoutservice", [
        _span(S1, C1, "hipstershop.CheckoutService/PlaceOrder", 2, "1000000200000",
              "1000040000000", _grpc("PlaceOrder", "0"))])
    cu = _res("currencyservice", "currencyservice", [
        _span(S2, C2, "hipstershop.CurrencyService/Convert", 2, "1000000150000",
              "1000000400000", _grpc("Convert", "0"))])
    atk = _res("cartservice", "attacker-pod", [
        _span(ATK, "", "hipstershop.CartService/GetCart", 2, "1000000000000", "1000001000000",
              [], status={"code": "STATUS_CODE_ERROR"})])
    return [{"resourceSpans": [fe, co]}, {"resourceSpans": [cu, atk]}]


def _write(path, requests):
    path.write_text("\n".join(json.dumps(r) for r in requests) + "\n")
    return path


def _convert(otlp, case):
    """The converted case the way export_case.sh builds it (converter, then add_sender)."""
    conv = pytest.importorskip("RCAEval.convert.otlp")
    from provrca_bench.trackb import add_sender as ads
    case.mkdir(parents=True, exist_ok=True)
    conv.read_otlp_traces(str(otlp)).to_csv(case / "traces.csv", index=False)
    t = pd.read_csv(case / "traces.csv", dtype={"spanID": str, "parentSpanID": str,
                                                "traceID": str}, keep_default_na=False)
    ads.add_trace_sender(t, ads.sender_map([otlp])).to_csv(case / "traces.csv", index=False)
    return case / "traces.csv"


# ---- independence (review change 7) ----------------------------------------------------

def test_live_reader_imports_no_converter_code():
    tree = ast.parse(Path(lr.__file__).read_text())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    mods |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    for m in mods:
        assert not m.startswith("RCAEval"), m
        assert m not in {"provrca_bench.trackb.otlp", "provrca_bench.trackb.add_sender",
                         "provrca_bench.trackb.g1"}, m
        assert not m.startswith("provrca_bench.trackb"), m   # no Track B helper at all
    assert mods & {"provrca_bench.provrca.chain", "provrca_bench.provrca.rules"}


# ---- the reader -----------------------------------------------------------------------

def test_read_otlp_columns(tmp_path):
    rows, stats = lr.read_otlp(_write(tmp_path / "o.jsonl", _stream()))
    assert stats["spans"] == len(rows) == 7 and stats["requests"] == 2
    assert stats["resources"] == 4
    r = rows.set_index("spanID")
    # file order, lower-case hex
    assert list(rows.spanID) == [x.lower() for x in (ROOT, C1, C2, HTTP, S1, S2, ATK)]
    assert list(rows.line) == [0, 0, 0, 0, 0, 1, 1]
    assert r.loc[C1.lower(), "parentSpanID"] == ROOT.lower() and r.loc[ROOT.lower(), "parentSpanID"] == ""
    assert r.loc[ROOT.lower(), "duration"] == "100000"            # 100000.999 us -> floor
    assert r.loc[HTTP.lower(), "duration"] == "0"
    assert r.loc[HTTP.lower(), "statusCode"] == "503"             # ERROR + HTTP code
    assert r.loc[ATK.lower(), "statusCode"] == "2"                # ERROR, no code -> UNKNOWN
    assert r.loc[ROOT.lower(), "statusCode"] == "0"
    assert r.loc[C2.lower(), "duration"] == "100"                 # JSON numbers accepted too
    assert r.loc[S1.lower(), ["serviceName", "sender", "methodName"]].tolist() == \
        ["checkoutservice", "checkoutservice", "PlaceOrder"]
    assert r.loc[ATK.lower(), ["serviceName", "sender"]].tolist() == ["cartservice", "attacker-pod"]
    assert all(isinstance(v, str) for v in rows.drop(columns="line").iloc[0])


def test_read_otlp_counts_resources_without_sender(tmp_path):
    p = _write(tmp_path / "o.jsonl", [{"resourceSpans": [_res("x", None, [
        _span("01" * 8, "", "op", 1, "1", "2001")])]}])
    rows, stats = lr.read_otlp(p)
    assert stats["resources_without_sender"] == 1 and rows.sender.iloc[0] == ""


# ---- G1-T4 ----------------------------------------------------------------------------

def test_g1_t4_equivalent_on_synthetic_stream(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    res = lr.g1_t4(otlp, traces)
    assert res["result"] == "pass", res
    eq = res["equivalence"]
    assert eq["identical"] == 7 and eq["mismatched"] == 0
    assert res["span_counts"] == {"otlp_spans": 7, "traces_rows": 7, "equal": True,
                                  "per_id": {"ids": 0, "rows_live_minus_converted": 0,
                                             "examples": []}}
    v = eq["live_verdicts"]
    # the stream exercises attribution, R1 pass, R1 fail and unwitnessed spans
    assert any(k.endswith("ATTR_MISMATCH/sender_unmapped") for k in v)
    assert any("/OK_ENCLOSED/" in k for k in v) and any("/R1_ENCLOSURE_FAIL/" in k for k in v)
    assert all(d["differ"] == 0 for d in res["column_diffs"].values())


# ---- the window trim (K40, 13 Dec 2026) -----------------------------------------------

def _window_of(traces_csv):
    t = pd.read_csv(traces_csv)
    return int(t.startTime.min() // 1_000_000), int(t.startTime.max() // 1_000_000)


def test_g1_t4_filters_the_live_side_only_when_the_case_is_trimmed(tmp_path):
    """A trimmed case: the live side is cut to the same window, and the gate still passes.

    The trim (K40) bounds an exported case to its capture window, so the live stream has to be
    bounded the same way or G1-T4's strict span-count equality fails by construction. The window
    is read from the case's own ``window_trim.json`` -- not from ``trackb.window``, which this
    reader must not import -- so this also checks the two agree on what the window was.
    """
    otlp = _write(tmp_path / "o.jsonl", _stream())
    case = tmp_path / "case"
    traces = _convert(otlp, case)

    # keep every span but the last, by ending the window one microsecond before it starts
    t = pd.read_csv(traces)
    start_s = int(t.startTime.min() // 1_000_000)
    last = int(t.startTime.max())
    end_s = (last - 1) // 1_000_000
    kept = t[(t.startTime >= start_s * 1_000_000) & (t.startTime <= end_s * 1_000_000)]
    assert 0 < len(kept) < len(t), "fixture must drop at least one span and keep some"
    kept.to_csv(traces, index=False)
    (case / "window_trim.json").write_text(json.dumps(
        {"window": {"start": start_s, "end": end_s, "seconds": end_s - start_s}}))

    res = lr.g1_t4(otlp, traces)
    f = res["live_window_filter"]
    assert f is not None and f["window"]["start"] == start_s and f["window"]["end"] == end_s
    assert f["input"] == len(t) and f["kept"] == len(kept)
    assert f["kept"] + f["dropped_before_start"] + f["dropped_after_end"] == f["input"]
    assert res["span_counts"]["otlp_spans"] == res["span_counts"]["traces_rows"] == len(kept)
    assert res["span_counts"]["equal"] is True
    assert res["result"] == "pass", res


def test_g1_t4_does_not_filter_an_untrimmed_case(tmp_path):
    """No ``window_trim.json``: neither side is filtered, so the 41 earlier cases are unaffected."""
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    assert not (tmp_path / "case" / "window_trim.json").exists()
    res = lr.g1_t4(otlp, traces)
    assert res["live_window_filter"] is None
    assert res["span_counts"]["otlp_spans"] == 7 and res["result"] == "pass"


def test_g1_t4_live_only_never_filters(tmp_path):
    """``traces=None`` has no case to read a window from, so no filter is applied."""
    otlp = _write(tmp_path / "o.jsonl", _stream())
    res = lr.g1_t4(otlp)
    assert res["result"] == "live_only" and res["live_window_filter"] is None


def test_live_reader_reads_the_window_without_importing_trackb(tmp_path):
    """The filter is a plain comparison on the artefact: independence is what makes G1-T4 worth
    running, so the window must not arrive by importing the module that wrote it."""
    src = Path(lr.__file__).read_text()
    assert "window_trim.json" in src        # the window comes from the case's own artefact
    tree = ast.parse(src)                   # and not from an import (checked on the AST, because
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}   # the docstring
    mods |= {a.name for n in ast.walk(tree) for a in getattr(n, "names", [])     # names the module
             if isinstance(n, ast.Import)}                                      # it must not use)
    assert not any(m and m.startswith("provrca_bench.trackb") for m in mods), mods


def test_g1_t4_window_filter_is_exact_not_whole_second(tmp_path):
    """A span starting inside ``[end, end+1)`` is outside the window and must be dropped."""
    otlp = _write(tmp_path / "o.jsonl", _stream())
    case = tmp_path / "case"
    traces = _convert(otlp, case)
    t = pd.read_csv(traces)
    end_s = int(t.startTime.max() // 1_000_000)        # the last span starts inside this second
    assert int(t.startTime.max()) > end_s * 1_000_000, "fixture needs a sub-second offset"
    t[t.startTime < end_s * 1_000_000].to_csv(traces, index=False)
    (case / "window_trim.json").write_text(json.dumps(
        {"window": {"start": int(t.startTime.min() // 1_000_000), "end": end_s - 1,
                    "seconds": 1}}))
    res = lr.g1_t4(otlp, traces)
    assert res["live_window_filter"]["dropped_after_end"] >= 1
    assert res["result"] == "pass", res


def test_g1_t4_detects_a_changed_verdict_and_names_the_column(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    t = lr.read_converted(traces)
    t.loc[t.spanID == S2.lower(), "duration"] = "50"               # a conversion step shortens it
    t.to_csv(traces, index=False)
    res = lr.g1_t4(otlp, traces)
    assert res["result"] == "fail"
    assert [m["spanID"] for m in res["equivalence"]["mismatch_examples"]] == [S2.lower()]
    assert res["column_diffs"]["duration"]["differ"] == 1


def test_g1_t4_span_count_difference_is_itemised(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    t = lr.read_converted(traces)
    t[t.spanID != HTTP.lower()].to_csv(traces, index=False)
    res = lr.g1_t4(otlp, traces)
    assert res["result"] == "fail" and not res["span_counts"]["equal"]
    assert res["span_counts"]["per_id"]["examples"] == [
        {"spanID": HTTP.lower(), "live_rows": 1, "converted_rows": 0}]
    assert res["equivalence"]["only_live_examples"] == [HTTP.lower()]


def test_duplicate_ids_from_different_senders_are_reported_not_dropped(tmp_path):
    reqs = _stream()
    # the attacker re-sends checkout's server span id, claiming checkoutservice, shorter
    reqs.append({"resourceSpans": [_res("checkoutservice", "attacker-pod", [
        _span(S1, C1, "hipstershop.CheckoutService/PlaceOrder", 2, "1000000200000",
              "1000000300000", _grpc("PlaceOrder", "0"))])]})
    otlp = _write(tmp_path / "o.jsonl", reqs)
    res = lr.g1_t4(otlp)                                           # live side only
    assert res["result"] == "live_only" and res["otlp_stats"]["spans"] == 8
    d = res["duplicates_live"]
    assert d["ids"] == 1 and d["rows"] == 2 and d["ids_different_senders"] == 1
    assert d["examples"][0]["spanID"] == S1.lower()
    assert d["examples"][0]["senders"] == ["checkoutservice", "attacker-pod"]
    # the converted side cannot be made: add_sender refuses duplicate ids (review change 7)
    from provrca_bench.trackb import add_sender as ads
    with pytest.raises(ads.DuplicateSpanId):
        _convert(otlp, tmp_path / "case")


def test_compare_is_per_id_multiset():
    a = pd.DataFrame({"spanID": ["x", "x", "y"], "verdict": ["A", "B", "C"],
                      "reason": ["r", "s", "t"], "detail": ["", "", ""]})
    b = a.iloc[[1, 0, 2]].reset_index(drop=True)
    assert lr.compare(a, b)["mismatched"] == 0
    c = a.assign(verdict=["A", "A", "C"])
    assert lr.compare(a, c)["mismatched"] == 1


# ---- post-build review points 4-6 -----------------------------------------------------
# frontend -> checkout PlaceOrder pairs under ROOT, one per code case (server enclosed by client,
# so R1 holds wherever it applies and only R2 moves)
CODE_PAIRS = {   # name: (client span id, server span id, client code, server code)
    "conflict": ("2000000000000020", "2100000000000021", 0, 13),    # R2_STATUS_CONFLICT
    "ok_nonzero": ("2200000000000022", "2300000000000023", 5, 5),   # OK_STATUS on 5/5
    "cancelled": ("2400000000000024", "2500000000000025", 1, 0),    # grpc_client_generated 1
    "deadline": ("2600000000000026", "2700000000000027", 4, 0),     # grpc_client_generated 4
    "unavailable": ("2800000000000028", "2900000000000029", 14, 0), # R1 proxy_timeout_possible, R2 client_generated_possible
}


def _code_stream(container="scopeSpans"):
    reqs = _stream()
    fe, co = [], []
    for i, (c, sv, cc, sc) in enumerate(CODE_PAIRS.values()):
        t = 1000001000000 + i * 1000000
        fe.append(_span(c, ROOT, "hipstershop.CheckoutService/PlaceOrder", 3, str(t),
                        str(t + 900000), _grpc("PlaceOrder", str(cc))))
        co.append(_span(sv, c, "hipstershop.CheckoutService/PlaceOrder", 2, str(t + 100000),
                        str(t + 800000), _grpc("PlaceOrder", str(sc))))
    # raw-field cases: the conflict's server span says status ERROR (agreeing); the 5/5 server
    # span says ERROR too; the 14-client span keeps status UNSET with a non-zero code; one
    # server span says ERROR with gRPC code 0; one client span has kind INTERNAL
    co[0]["status"] = {"code": 2}
    co[1]["status"] = {"code": "STATUS_CODE_ERROR"}
    co[2]["status"] = {"code": 2}                       # ERROR, gRPC 0
    fe[3]["kind"] = 1                                   # a client-role span of kind INTERNAL
    r_fe = _res("frontendservice", "frontend", fe)
    r_co = _res("checkoutservice", "checkoutservice", co)
    if container != "scopeSpans":
        for r in (r_fe, r_co):
            r[container] = [{"instrumentationLibrary": {"name": "t"}, "spans":
                             r.pop("scopeSpans")[0]["spans"]}]
    reqs.append({"resourceSpans": [r_fe, r_co]})
    return reqs


def _rec(j, sid):
    r = j[j.spanID == sid.lower()]
    assert len(r) == 1
    return r.iloc[0]


def test_full_record_on_code_cases(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _code_stream())
    traces = _convert(otlp, tmp_path / "case")
    res = lr.g1_t4(otlp, traces, controls=True)
    assert res["result"] == "pass", res["fail_reasons"]
    eq = res["equivalence"]
    assert eq["fields_compared"] == lr.RECORD_FIELDS and eq["mismatched"] == 0
    assert eq["identical"] == 7 + 2 * len(CODE_PAIRS)
    cfg, smap = lr.Config.load(lr.TRACKB_CONFIG), lr.load_sender_map()
    for side in (lr.read_otlp(otlp)[0], lr.read_converted(traces)):
        j = lr.judge(side, cfg, smap)
        r = {k: _rec(j, v[1]) for k, v in CODE_PAIRS.items()}
        assert (r["conflict"].reason, r["conflict"].verdict) == ("R2_STATUS_CONFLICT", "contradicted")
        assert (r["conflict"].r1_reason, r["conflict"].r2_reason) == ("OK_ENCLOSED", "R2_STATUS_CONFLICT")
        assert (r["conflict"].server_code, r["conflict"].client_code) == ("13", "0")
        # OK_STATUS with non-zero codes on both sides; combine() shows R1's OK_ENCLOSED
        assert r["ok_nonzero"].reason == "OK_ENCLOSED" and r["ok_nonzero"].r2_reason == "OK_STATUS"
        assert (r["ok_nonzero"].server_code, r["ok_nonzero"].client_code) == ("5", "5")
        for k, d in (("cancelled", "client_cancelled"), ("deadline", "client_deadline")):
            assert (r[k].r1_reason, r[k].r1_detail) == ("NA_BOUNDARY", d)
            assert (r[k].r2_reason, r[k].r2_detail) == ("NA_STATUS_LOSSY", d)
        u = r["unavailable"]
        # since the 29 Nov amendment R1 abstains on client 14 (proxy_timeout_possible); both rules unknown
        assert (u.reason, u.r1_reason, u.r1_detail) == ("NA_BOUNDARY", "NA_BOUNDARY", "proxy_timeout_possible")
        assert (u.r2_reason, u.r2_detail, u.client_code) == ("NA_STATUS_LOSSY",
                                                             "client_generated_possible", "14")
        assert u.route == "frontendservice>checkoutservice/PlaceOrder" and u.tier == "STRONG"
        assert u.partner == CODE_PAIRS["unavailable"][0].lower()
    cov = eq["live_rule_coverage"]
    assert cov["pairs_server_code_nonzero"] == 2 and cov["pairs_client_code_nonzero"] == 4
    assert cov["r2"]["R2_STATUS_CONFLICT/"] == 1


@pytest.mark.parametrize("which,row,code,field", [
    ("server", "conflict_srv", "13", "server_code"), ("client", "c1", "13", "client_code")])
def test_status_code_negative_control_on_file(tmp_path, which, row, code, field):
    """A conversion step that changes statusCode makes G1-T4 fail and names the field. The client
    case moves only R2 (combine keeps R1's OK_ENCLOSED), so the old (verdict, reason, detail)
    comparison would have passed it."""
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    t = lr.read_converted(traces)
    sid = S1.lower() if which == "server" else C1.lower()
    t.loc[t.spanID == sid, "statusCode"] = code
    t.to_csv(traces, index=False)
    res = lr.g1_t4(otlp, traces)
    assert res["result"] == "fail"
    eq = res["equivalence"]
    assert eq["mismatched"] == 1 and eq["mismatch_examples"][0]["spanID"] == S1.lower()
    assert field in eq["fields_differing"] and field in eq["mismatch_examples"][0]["fields"]
    assert eq["field_differences"]["r2_reason"]["differ"] == 1
    assert res["column_diffs"]["statusCode"]["differ"] == 1
    assert "statusCode" not in [c for c, d in res["column_diffs"].items() if d["differ"] == 0]
    if which == "server":
        assert eq["verdict_key_mismatched"] == 1 and "verdict" in eq["fields_differing"]
    else:
        assert eq["verdict_key_mismatched"] == 0 and "verdict" not in eq["fields_differing"]
        assert set(eq["fields_differing"]) == {"r2_reason", "r2_detail", "client_code"}


def test_in_memory_negative_controls(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _stream())
    res = lr.g1_t4(otlp, _convert(otlp, tmp_path / "case"), controls=True)
    nc = res["negative_controls"]
    assert res["result"] == "pass" and nc["ok"]
    assert nc["target"]["server_spanID"] == S1.lower() and nc["target"]["client_spanID"] == C1.lower()
    c = {x["control"]: x for x in nc["controls"]}
    assert c["server_statusCode"]["detected"] and "server_code" in c["server_statusCode"]["fields_differing"]
    assert c["server_statusCode"]["would_old_check_see_it"]
    assert c["client_statusCode"]["detected"] and not c["client_statusCode"]["would_old_check_see_it"]
    assert c["client_statusCode"]["column_diffs"] == {"statusCode": 1}
    assert "server_us" in c["server_duration"]["fields_differing"]


def test_undetected_control_fails_the_stream(tmp_path, monkeypatch):
    """A blind comparison (one that never reports a mismatch) is caught by the controls."""
    otlp = _write(tmp_path / "o.jsonl", _stream())
    traces = _convert(otlp, tmp_path / "case")
    real = lr.compare
    monkeypatch.setattr(lr, "compare", lambda a, b, limit=20: real(a, a, limit))
    res = lr.g1_t4(otlp, traces, controls=True)
    assert res["result"] == "fail" and "a negative control was not detected" in res["fail_reasons"]
    assert not any(c["detected"] for c in res["negative_controls"]["controls"])


def test_raw_diagnostics(tmp_path):
    otlp = _write(tmp_path / "o.jsonl", _code_stream())
    res = lr.g1_t4(otlp)
    d = res["raw_diagnostics"]
    k = d["kind_role_inconsistent"]
    assert k["client_role_kind_not_client"] == 1 and k["server_role_kind_not_server"] == 0
    assert k["examples"][0]["spanID"] == CODE_PAIRS["deadline"][0].lower()
    assert d["kind_vs_role"]["server"] == {"SPAN_KIND_SERVER": 2 + len(CODE_PAIRS)}
    s = d["status_vs_grpc_code"]
    assert s["error_status_grpc_code_0"] == 1
    assert s["error_status_grpc_code_0_examples"][0]["spanID"] == CODE_PAIRS["cancelled"][1].lower()
    # non-zero gRPC codes with status UNSET: clients 5, 1, 4, 14 (the 13 and 5 servers say ERROR)
    assert s["unset_or_ok_status_grpc_code_nonzero"] == 4
    assert s["error_status_no_grpc_code"] == 2                      # the HTTP span, the attacker
    assert d["otel_status_counts"]["ERROR"] == 5
    st = res["otlp_stats"]
    assert st["resources_by_scope_container"] == {"scopeSpans": 6}
    assert st["enum_json_types"]["status.code"]["str"] == 2


def _convert_legacy(otlp, norm, case):
    conv = pytest.importorskip("RCAEval.convert.otlp")
    from provrca_bench.trackb import add_sender as ads
    case.mkdir(parents=True, exist_ok=True)
    conv.read_otlp_traces(str(otlp)).to_csv(case / "traces.csv", index=False)
    t = pd.read_csv(case / "traces.csv", dtype=str, keep_default_na=False)
    smap = ads.sender_map([norm])
    t.assign(sender=t.spanID.map(smap).fillna("")).to_csv(case / "traces.csv", index=False)
    return case / "traces.csv"


@pytest.mark.parametrize("both", [False, True])
def test_legacy_instrumentation_library_spans(tmp_path, both):
    reqs = _code_stream("instrumentationLibrarySpans")
    if both:   # a resource carrying both containers: both are read, and it is counted
        r = reqs[-1]["resourceSpans"][0]
        r["scopeSpans"] = [{"scope": {"name": "s"}, "spans": [
            _span("3000000000000030", ROOT, "internal", 1, "1000000000000", "1000000000500")]}]
    otlp = _write(tmp_path / "o.jsonl", reqs)
    # trackb.add_sender (via trackb.otlp) reads scopeSpans only, so it refuses the legacy form
    # loudly (MissingSender) rather than mis-attributing; documented, not changed here. The
    # converted side is therefore RCAEval's converter on the legacy file, with the sender column
    # taken from a scopeSpans rewrite of the same stream.
    from provrca_bench.trackb import add_sender as ads
    with pytest.raises(ads.MissingSender):
        _convert(otlp, tmp_path / "refused")
    norm = []
    for q in reqs:
        q = json.loads(json.dumps(q))
        for r in q["resourceSpans"]:
            for x in r.pop("instrumentationLibrarySpans", []):
                r.setdefault("scopeSpans", []).append(x)
        norm.append(q)
    norm = _write(tmp_path / "norm.jsonl", norm)
    rows, st = lr.read_otlp(otlp)
    sc = st["scope_containers"]["instrumentationLibrarySpans"]
    assert sc["resources"] == 2 and sc["spans"] == 2 * len(CODE_PAIRS)
    assert sc["scope_field_names"] == {"instrumentationLibrary,spans": 2}
    assert sc["scope_names"] == {"t": 2}
    if not both:
        assert st["resources_by_scope_container"] == {"scopeSpans": 4,
                                                      "instrumentationLibrarySpans": 2}
        assert len(rows) == 7 + 2 * len(CODE_PAIRS)
        res = lr.g1_t4(otlp, _convert_legacy(otlp, norm, tmp_path / "case"), controls=True)
        assert res["result"] == "pass", res["fail_reasons"]
        assert res["equivalence"]["identical"] == 7 + 2 * len(CODE_PAIRS)
    else:
        assert st["resources_by_scope_container"]["scopeSpans+instrumentationLibrarySpans"] == 1
        assert len(rows) == 8 + 2 * len(CODE_PAIRS)
        # the converter reads only scopeSpans when both exist: G1-T4 must say so, not pass
        res = lr.g1_t4(otlp, _convert_legacy(otlp, norm, tmp_path / "case"))
        assert res["result"] == "fail" and "span counts differ" in res["fail_reasons"]


def test_wording_is_shared_specification():
    doc = " ".join(lr.__doc__.split())
    assert "independent implementation of a shared specification (RCAEval's converter" in doc
    assert "not against a lossy specification" in lr.WORDING
