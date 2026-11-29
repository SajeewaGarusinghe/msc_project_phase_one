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
OB_DEPLOYMENTS = {"adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice",
                  "frontend", "loadgenerator", "paymentservice", "productcatalogservice",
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
