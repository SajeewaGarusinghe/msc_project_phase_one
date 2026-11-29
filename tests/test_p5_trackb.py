"""P5 (Track B) offline unit tests: ``trackb.add_sender`` and the closed Track B sender map on
Track B-shaped rows. The live checks (G1-T1, G1-T2, the CapEff audit, the clean case) run on the
cluster: ``trackb/scripts/run_tests.sh``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from provrca_bench.provrca import attribution as attr
from provrca_bench.provrca.chain import judge_logs, judge_spans
from provrca_bench.provrca.rules import Config
from provrca_bench.trackb import add_sender as ads
from provrca_bench.trackb import kubelogs
from provrca_bench.trackb.attacker import _hex_to_b64, send_log_rows
from provrca_bench.trackb.g1 import SENDER_MAP, load_sender_map
from provrca_bench.trackb.otlp import span_rows
from provrca_bench.trackb.payload import handmade

CFG = Config.load()
# loadgenerator emits no spans and is not in the sender map (post-build security review, fix 5)
OB_DEPLOYMENTS = {"adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice",
                  "frontend", "paymentservice", "productcatalogservice",
                  "recommendationservice", "shippingservice"}


# ---- OTLP helpers ---------------------------------------------------------------------

def _res(service, sender, spans):
    attrs = [{"key": "service.name", "value": {"stringValue": service}}]
    if sender is not None:
        attrs.append({"key": "provrca.sender", "value": {"stringValue": sender}})
    return {"resource": {"attributes": attrs}, "scopeSpans": [{"spans": spans}]}


def _span(sid, parent="", name="op", kind=2, method=None):
    a = [{"key": "rpc.method", "value": {"stringValue": method}}] if method else []
    return {"traceId": "ab" * 16, "spanId": sid, "parentSpanId": parent, "name": name,
            "kind": kind, "startTimeUnixNano": "1000000000", "endTimeUnixNano": "1002000000",
            "attributes": a}


def _otlp(tmp_path, *resource_spans, name="otlp.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(json.dumps({"resourceSpans": [rs]}) for rs in resource_spans) + "\n")
    return p


def _traces_csv(case, ids, services):
    case.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"time": 1, "traceID": "ab" * 16, "spanID": ids, "serviceName": services,
                  "methodName": "", "operationName": "op", "startTimeMillis": 1000,
                  "startTime": 1_000_000, "duration": 2000, "statusCode": 0,
                  "parentSpanID": ""}).to_csv(case / "traces.csv", index=False)


# ---- the Track B sender map -----------------------------------------------------------

def test_sender_map_shape():
    m = load_sender_map()
    assert set(m) == OB_DEPLOYMENTS
    assert m["frontend"] == "frontendservice"
    assert all(v == k for k, v in m.items() if k != "frontend")
    assert "attacker-pod" not in m and "strip-check" not in m and attr.UNATTRIBUTED not in m
    assert json.loads(Path(SENDER_MAP).read_text()) == m      # flat: no comment keys


def _rows(pairs):
    """Track B-shaped rows: (serviceName claim, sender deployment) with unique span ids."""
    return pd.DataFrame({"spanID": [f"{i:016x}" for i in range(len(pairs))],
                         "parentSpanID": "", "serviceName": [c for c, _ in pairs],
                         "sender": [s for _, s in pairs], "methodName": "", "operationName": "op",
                         "duration": "1000", "statusCode": "0"})


def test_closed_map_accepts_every_genuine_ob_span():
    m = load_sender_map()
    rows = _rows([(svc, dep) for dep, svc in m.items()])
    j = judge_spans(rows, CFG, sender_map=m)
    assert (j.reason != "ATTR_MISMATCH").all()


@pytest.mark.parametrize("claim,sender,detail", [
    ("cartservice", "attacker-pod", attr.SENDER_UNMAPPED),        # T1: foothold claims a victim
    ("frontendservice", "attacker-pod", attr.SENDER_UNMAPPED),
    ("attacker-pod", "attacker-pod", attr.SENDER_UNMAPPED),       # claim == sender, still unmapped
    ("frontendservice", "strip-check", attr.SENDER_UNMAPPED),
    ("UNATTRIBUTED", "UNATTRIBUTED", attr.SENDER_UNATTRIBUTED),   # review change 2
    ("frontendservice", "UNATTRIBUTED", attr.SENDER_UNATTRIBUTED),
    ("frontendservice", "checkoutservice", attr.CLAIM_NOT_SENDER),  # T2: target claims its caller
    ("frontend", "frontend", attr.CLAIM_NOT_SENDER),              # deployment name is not the claim
    ("checkoutservice", "frontend", attr.CLAIM_NOT_SENDER),
])
def test_closed_map_rejects(claim, sender, detail):
    m = load_sender_map()
    rows = _rows([(claim, sender), ("currencyservice", "currencyservice")])
    j = judge_spans(rows, CFG, sender_map=m)
    assert j.reason.iloc[0] == "ATTR_MISMATCH" and j.detail.iloc[0] == detail
    assert j.reason.iloc[1] != "ATTR_MISMATCH"


def test_track_b_log_lines_sender_is_stream():
    m = {k: k for k in ("frontend", "cartservice")}
    logs = pd.DataFrame({"container_name": ["frontend", "cartservice", "frontend"],
                         "sender": ["frontend", "cartservice", "attacker-pod"]})
    j = judge_logs(logs, sender_map=m)
    assert list(j.reason) == ["NO_WITNESS", "NO_WITNESS", "ATTR_MISMATCH"]


def test_otlp_rows_read_sender_from_resource(tmp_path):
    p = _otlp(tmp_path, _res("frontendservice", "frontend", [_span("01" * 8)]),
              _res("cartservice", "attacker-pod", [_span("02" * 8, kind=3, method="GetCart")]),
              _res("x", None, [_span("03" * 8)]))
    r = span_rows(p)
    assert list(r.sender) == ["frontend", "attacker-pod", ""]
    assert r.methodName.iloc[1] == "GetCart" and r.duration.iloc[0] == "2000"
    with pytest.raises(attr.MissingSender):              # no sender is an error, never a pass
        judge_spans(r.drop(columns="line"), CFG, sender_map=load_sender_map())


# ---- add_sender -----------------------------------------------------------------------

def test_add_sender_adds_collector_sender(tmp_path):
    p = _otlp(tmp_path, _res("frontendservice", "frontend", [_span("0a" * 8)]),
              _res("cartservice", "attacker-pod", [_span("0b" * 8)]))
    case = tmp_path / "case"
    _traces_csv(case, ["0a" * 8, "0b" * 8], ["frontendservice", "cartservice"])
    out = ads.run(case, [p])
    t = pd.read_csv(case / "traces.csv", dtype=str)
    assert list(t.sender) == ["frontend", "attacker-pod"]
    assert out["traces_by_sender"] == {"frontend": 1, "attacker-pod": 1}


def test_add_sender_fails_on_duplicate_span_id_in_otlp(tmp_path):
    # the same span id from two senders: an attack class, never silently resolved
    p = _otlp(tmp_path, _res("frontendservice", "frontend", [_span("0c" * 8)]),
              _res("frontendservice", "attacker-pod", [_span("0c" * 8)]))
    case = tmp_path / "case"
    _traces_csv(case, ["0c" * 8, "0c" * 8], ["frontendservice", "frontendservice"])
    before = (case / "traces.csv").read_bytes()
    with pytest.raises(ads.DuplicateSpanId):
        ads.run(case, [p])
    assert (case / "traces.csv").read_bytes() == before          # nothing written
    assert ads.main([str(case), str(p)]) == 1


def test_add_sender_fails_on_duplicate_even_with_same_sender_across_files(tmp_path):
    a = _otlp(tmp_path, _res("frontendservice", "frontend", [_span("0d" * 8)]), name="a.jsonl")
    b = _otlp(tmp_path, _res("frontendservice", "frontend", [_span("0d" * 8)]), name="b.jsonl")
    with pytest.raises(ads.DuplicateSpanId):
        ads.sender_map([a, b])


def test_add_sender_fails_on_duplicate_span_id_in_traces_csv(tmp_path):
    t = pd.DataFrame({"spanID": ["0e" * 8, "0E" * 8]})
    with pytest.raises(ads.DuplicateSpanId):
        ads.add_trace_sender(t, {"0e" * 8: "frontend"})


def test_add_sender_fails_on_span_without_sender(tmp_path):
    p = _otlp(tmp_path, _res("frontendservice", None, [_span("0f" * 8)]))
    case = tmp_path / "case"
    _traces_csv(case, ["0f" * 8], ["frontendservice"])
    with pytest.raises(ads.MissingSender):
        ads.run(case, [p])
    with pytest.raises(ads.MissingSender):
        ads.add_trace_sender(pd.DataFrame({"spanID": ["11" * 8]}), {})


def test_add_sender_logs_copy_stream_identity(tmp_path):
    lg = pd.DataFrame({"container_name": ["frontend", "redis"], "message": ["a", "b"]})
    assert list(ads.add_log_sender(lg).sender) == ["frontend", "redis"]
    with pytest.raises(ads.MissingSender):
        ads.add_log_sender(pd.DataFrame({"container_name": ["", "x"]}))


# ---- kubelogs: the service comes from the stream, never the body ------------------------

def test_kubelogs_names_from_owner_not_body(tmp_path):
    def pod(name, rs):
        return {"metadata": {"name": name, "ownerReferences": [{"kind": "ReplicaSet", "name": rs}]}}
    (tmp_path / "pods.json").write_text(json.dumps({"items": [
        pod("frontend-77-abcde", "frontend-77"), pod("redis-cart-db-x1y2z", "redis-cart-db"),
        pod("loadgenerator-75-qwert", "loadgenerator-75")]}))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "frontend-77-abcde__server.log").write_text(
        '2026-11-29T05:00:00.123456789Z {"message":"request started","severity":"debug",'
        '"http.req.path":"/cart","container_name":"cartservice"}\n'
        "2026-11-29T05:00:01.000000000Z plain text line\n")
    (tmp_path / "logs" / "frontend-77-abcde__istio-proxy.log").write_text("2026-11-29T05:00:00Z x\n")
    (tmp_path / "logs" / "redis-cart-db-x1y2z__redis.log").write_text("2026-11-29T05:00:00Z ready\n")
    (tmp_path / "logs" / "loadgenerator-75-qwert__main.log").write_text("2026-11-29T05:00:00Z go\n")
    out = kubelogs.convert(tmp_path, tmp_path / "logs.jsonl")
    recs = [json.loads(x) for x in open(tmp_path / "logs.jsonl")]
    assert out["lines_by_container"] == {"frontend": 2, "redis": 1}
    assert recs[0]["container"] == "frontend"          # the body's container_name is ignored
    assert recs[0]["level"] == "debug" and recs[0]["req_path"] == "/cart"
    assert recs[1]["message"] == "plain text line"
    assert set(out["skipped_streams"]) == {"frontend-77-abcde__istio-proxy.log",
                                           "loadgenerator-75-qwert__main.log"}


# ---- the attacker's payload and send log ----------------------------------------------

def test_handmade_payload_and_send_log():
    reqs = handmade(now_ns=10**18)
    rows = [r for i, q in enumerate(reqs) for r in send_log_rows(q, i)]
    assert len(rows) == 50 and len({r["span_id"] for r in rows}) == 50
    claims = {r["claimed_service"] for r in rows}
    assert claims == {"frontendservice", "cartservice", "attacker-pod"}
    assert sum(1 for r in rows if r["kind"] == 3 and r["claimed_service"] == "frontendservice") == 16
    pre = [r for r in rows if r["preset_resource"]]
    assert len(pre) == 1 and pre[0]["preset_resource"]["k8s.deployment.name"] == "frontend"
    assert pre[0]["preset_resource"]["k8s.pod.uid"] == ""


def test_payload_ids_convert_to_protobuf_json():
    pytest.importorskip("opentelemetry.proto")
    from google.protobuf import json_format
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    req = handmade(now_ns=10**18, traces=1)[0]
    sid = req["resourceSpans"][0]["scopeSpans"][0]["spans"][1]["spanId"]
    msg = json_format.ParseDict(_hex_to_b64(json.loads(json.dumps(req))),
                                trace_service_pb2.ExportTraceServiceRequest())
    assert msg.resource_spans[0].scope_spans[0].spans[1].span_id.hex() == sid
    assert msg.resource_spans[0].scope_spans[0].spans[1].kind == 3


# ---- increment 5: Envoy access log artefact, gRPC code tally, K18 round trip ----------

def test_envoylogs_workload_from_stream_and_kept_out_of_logs_csv(tmp_path):
    from provrca_bench.trackb import envoylogs
    (tmp_path / "pods.json").write_text(json.dumps({"items": [
        {"metadata": {"name": "frontend-77-abcde",
                      "ownerReferences": [{"kind": "ReplicaSet", "name": "frontend-77"}]}}]}))
    (tmp_path / "logs").mkdir()
    out_entry = {"start_time": "2026-11-29T05:00:00.100Z", "response_flags": "UT", "grpc_status": 14,
                 "upstream_cluster": "outbound|7000||currencyservice.ob.svc.cluster.local",
                 "upstream_request_attempt_count": 1, "authority": "checkoutservice:5050"}
    in_entry = dict(out_entry, response_flags="-", grpc_status=0, upstream_cluster="inbound|8080||")
    (tmp_path / "logs" / "frontend-77-abcde__istio-proxy.log").write_text(
        f"2026-11-29T05:00:00.2Z {json.dumps(out_entry)}\n2026-11-29T05:00:00.3Z {json.dumps(in_entry)}\n"
        "2026-11-29T05:00:00.4Z 2026-11-29T05:00:00Z info envoy starting\n")
    (tmp_path / "logs" / "frontend-77-abcde__server.log").write_text("2026-11-29T05:00:00Z app\n")
    s = envoylogs.convert(tmp_path, tmp_path / "envoy.jsonl")
    recs = [json.loads(x) for x in open(tmp_path / "envoy.jsonl")]
    assert s["lines_by_kind"] == {"access": 2, "other": 1}
    assert {r["workload"] for r in recs} == {"frontend"}   # the stream, not the body's authority
    assert [r.get("direction") for r in recs] == ["outbound", "inbound", None]
    assert recs[0]["access"]["response_flags"] == "UT"
    k = kubelogs.convert(tmp_path, tmp_path / "logs.jsonl")   # proxy lines never reach logs.csv
    assert k["lines_by_container"] == {"frontend": 1}


def test_grpc_codes_tally_and_k18_round_trip(tmp_path):
    from provrca_bench.trackb import grpc_codes as gc

    def sp(sid, code, kind):
        s = _span(sid, kind=kind, name="hipstershop.CurrencyService/Convert", method="Convert")
        s["attributes"].append({"key": "rpc.grpc.status_code", "value": {"intValue": str(code)}})
        return s
    p = _otlp(tmp_path, _res("frontendservice", "frontend", [sp("01" * 8, 14, 3), sp("02" * 8, 0, 3)]),
              _res("currencyservice", "currencyservice", [sp("03" * 8, 1, 2)]))
    res, df = gc.span_codes(str(p), 0, start=0, inject=1, end=2)
    assert res["totals"]["post"] == {"spans": 3, "nonzero": 2, "nonzero_by_code": {"14": 1, "1": 1}}
    case = tmp_path / "case"
    _traces_csv(case, ["01" * 8, "02" * 8, "03" * 8], ["frontendservice"] * 2 + ["currencyservice"])
    t = pd.read_csv(case / "traces.csv", dtype={"spanID": str})
    t["statusCode"] = [14, 0, 1]
    t.to_csv(case / "traces.csv", index=False)
    assert gc.k18(df, str(case / "traces.csv"))["result"] == "pass"
    t["statusCode"] = [0, 0, 1]                    # a non-zero code lost in conversion
    t.to_csv(case / "traces.csv", index=False)
    k = gc.k18(df, str(case / "traces.csv"))
    assert k["result"] == "fail" and k["differ"] == ["01" * 8]


# ---- G1-T2 judge: the forge test and its own-claim control (post-build review, fix 2) ---

def _t2_capture(tmp_path, claim, ids, sender="checkoutservice"):
    res = _res(claim, sender, [_span(i, kind=3, name="hipstershop.PaymentService/Charge",
                                                 method="Charge") for i in ids])
    res["resource"]["attributes"].append({"key": "k8s.pod.name",
                                          "value": {"stringValue": "checkoutservice-abc"}})
    return _otlp(tmp_path, res)


def _t2(tmp_path, capsys, claim, mode):
    from provrca_bench.trackb import g1
    ids = [f"{i:016x}" for i in range(1, 4)]
    cap = _t2_capture(tmp_path, claim, ids)
    probe = json.dumps({"ok": True, "span_ids": ids})
    rc = g1.main(["t2", "--capture", str(cap), "--probe", probe, "--target", "checkoutservice",
                  "--target-pod", "checkoutservice-abc", "--caller-deployment", "frontend",
                  "--claim", claim, "--mode", mode])
    return rc, json.loads(capsys.readouterr().out)


def test_g1_t2_own_claim_control_is_accepted_and_labelled_residual(tmp_path, capsys):
    rc, r = _t2(tmp_path, capsys, "checkoutservice", "own")
    assert rc == 0 and all(r["checks"].values())
    assert r["kind"] == "control_documents_residual" and r["result"] == "residual_reproduced"
    assert r["result"] != "pass" and "ATTR_MISMATCH" not in r["by_reason"]


def test_g1_t2_own_claim_control_fails_if_claim_is_rejected(tmp_path, capsys):
    rc, r = _t2(tmp_path, capsys, "frontendservice", "own")   # not the target's own service
    assert rc == 1 and r["result"] == "fail"
    assert not r["checks"]["accepted_by_attribution"]


def test_g1_t2_own_claim_control_fails_if_attribution_rejects_correct_claim(tmp_path, capsys):
    # isolates the attribution path (senior review): right claim, wrong sender
    from provrca_bench.trackb import g1
    ids = [f"{i:016x}" for i in range(1, 4)]
    cap = _t2_capture(tmp_path, "checkoutservice", ids, sender="frontend")
    rc = g1.main(["t2", "--capture", str(cap), "--probe", json.dumps({"ok": True, "span_ids": ids}),
                  "--target", "checkoutservice", "--target-pod", "checkoutservice-abc",
                  "--caller-deployment", "frontend", "--claim", "checkoutservice", "--mode", "own"])
    r = json.loads(capsys.readouterr().out)
    assert rc == 1 and r["result"] == "fail"
    assert r["checks"]["claim_is_targets_own_service"] and not r["checks"]["accepted_by_attribution"]


def test_g1_t2_forge_mode_unchanged(tmp_path, capsys):
    rc, r = _t2(tmp_path, capsys, "frontendservice", "forge")
    assert r["test"] == "G1-T2 writer separation" and "kind" not in r
    assert rc == 0 and r["result"] == "pass" and all(r["checks"].values())


# ---- log stream errors (restart capture, 29 Nov 2026) ---

def test_kubelogs_stream_error_lines_are_detected_and_never_parsed(tmp_path):
    from provrca_bench.trackb import kubelogs
    good = '2026-11-29T13:52:13.203858278Z {"message":"ok","severity":"info"}\n'
    bad = "failed to create fsnotify watcher: too many open files\n"
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "p-1__server.log").write_text(good + bad)
    (tmp_path / "logs" / "p-2__server.log").write_text(good)
    assert kubelogs.is_stream_error(bad) and not kubelogs.is_stream_error(good)
    assert not kubelogs.is_stream_error("\n")
    errs = kubelogs.stream_errors(tmp_path)
    assert list(errs) == ["p-1__server.log"] and errs["p-1__server.log"]["count"] == 1
