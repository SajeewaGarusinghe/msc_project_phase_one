"""P5 increment 6 offline tests: ``trackb.live_reader`` and the G1-T4 pre-conversion equivalence
check, on a tiny synthetic OTLP/JSON file. The converted side is made the way ``export_case.sh``
makes it (``RCAEval.convert.otlp`` then ``trackb.add_sender``); the test may import those, the
reader may not (review change 7).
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
