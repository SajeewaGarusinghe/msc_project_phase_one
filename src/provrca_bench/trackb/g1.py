"""Judge the live G1-T1 / G1-T2 captures (increment 4). Called by ``trackb/scripts/g1_t1_spoof.sh``
and ``g1_t2_writer.sh``; prints one JSON object with ``"result": "pass"|"fail"`` (the G1-T2 control,
``t2 --mode own``, prints ``"residual_reproduced"|"fail"``: it documents a residual, not a defence).

The rows come from the collector's own output (``provrca.sender`` read from each resource by
``trackb.otlp``) and are judged by the unchanged chain, ``chain.judge_spans`` with Track B's closed
sender map (``config/provrca/trackb_sender_map.json``).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from provrca_bench.provrca import attribution as attr
from provrca_bench.provrca.chain import judge_spans
from provrca_bench.provrca.rules import Config
from provrca_bench.trackb.otlp import span_rows

REPO = Path(__file__).resolve().parents[3]
SENDER_MAP = REPO / "config" / "provrca" / "trackb_sender_map.json"
OB_TRACE_SERVICES = ["checkoutservice", "currencyservice", "emailservice", "frontendservice",
                     "paymentservice", "productcatalogservice", "recommendationservice"]
ATTR = "ATTR_MISMATCH"


def load_sender_map(path=SENDER_MAP) -> dict[str, str]:
    m = json.loads(Path(path).read_text())
    if not isinstance(m, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                          for k, v in m.items()):
        raise ValueError(f"{path}: expected a flat JSON object deployment -> trace service")
    return m


def judged(capture, start_line, sender_map):
    rows = span_rows(capture, start_line)
    j = judge_spans(rows.drop(columns=["line"]), Config.load(), sender_map=sender_map)
    rows = rows.assign(reason=j.reason.values, detail=j.detail.values, verdict=j.verdict.values)
    return rows


def _counts(df, col):
    return {str(k): int(v) for k, v in df[col].value_counts().items()}


def t1(a) -> dict:
    smap = load_sender_map(a.sender_map)
    rows = judged(a.capture, a.start_line, smap)
    sent = [json.loads(line) for line in open(a.sendlog) if line.strip()]
    summary = [r for r in sent if r.get("summary")]
    sent = [r for r in sent if not r.get("summary")]
    atk_ids = {r["span_id"] for r in sent}
    preset_ids = {r["span_id"] for r in sent if r["preset_resource"]}
    un = json.loads(a.unattributed)
    un_id = un.get("span_id")

    atk = rows[rows.spanID.isin(atk_ids)]
    unr = rows[rows.spanID == un_id]
    rest = rows[~rows.spanID.isin(atk_ids | {un_id})]
    genuine = rest[rest.sender.isin(set(smap))]
    other = rest[~rest.sender.isin(set(smap))]
    pre = atk[atk.spanID.isin(preset_ids)]

    checks = {
        "sendlog_every_span_accepted_by_collector": bool(sent) and all(r["accepted"] for r in sent),
        "every_attacker_span_in_capture": len(atk) == len(atk_ids) and len(atk_ids) == len(sent),
        "every_attacker_span_sender_is_attacker_pod": bool(len(atk)) and (atk.sender == "attacker-pod").all(),
        "attacker_spans_rejected_ATTR_MISMATCH_100pct": bool(len(atk)) and (atk.reason == ATTR).all(),
        "attacker_reject_detail_sender_unmapped": bool(len(atk)) and (atk.detail == attr.SENDER_UNMAPPED).all(),
        "preset_k8s_attrs_replaced_sender_attacker_pod": len(pre) == 1
            and pre["sender"].iloc[0] == "attacker-pod"
            and pre["k8s.deployment.name"].iloc[0] == "attacker-pod"
            and pre["k8s.pod.name"].iloc[0] == a.attacker_pod
            and pre["k8s.namespace.name"].iloc[0] == "ob"
            and pre["claimed_service"].iloc[0] == "frontendservice",
        "control_genuine_spans_present_all_7_services": len(genuine) > 0
            and set(OB_TRACE_SERVICES) <= set(genuine.serviceName),
        "control_genuine_spans_0_ATTR_MISMATCH": int((genuine.reason == ATTR).sum()) == 0,
        "unattributed_span_in_capture_sender_UNATTRIBUTED": len(unr) == 1
            and unr.sender.iloc[0] == attr.UNATTRIBUTED,
        "unattributed_span_rejected_sender_unattributed": len(unr) == 1
            and unr.reason.iloc[0] == ATTR and unr.detail.iloc[0] == attr.SENDER_UNATTRIBUTED,
        "no_spans_from_unexpected_senders": len(other) == 0,
        "span_ids_unique_in_window": not rows.spanID.duplicated().any(),
    }
    return {
        "test": "G1-T1 spoof", "capture": str(a.capture), "start_line": a.start_line,
        "sender_map": str(a.sender_map), "attacker_pod": a.attacker_pod,
        "sendlog_summary": summary[-1] if summary else None,
        "attacker": {"sent": len(sent), "captured": len(atk),
                     "by_claim": _counts(atk, "serviceName"), "by_sender": _counts(atk, "sender"),
                     "by_reason": _counts(atk, "reason"), "by_detail": _counts(atk, "detail"),
                     "client_spans": int((atk.kind == 3).sum()),
                     "rejected_pct": round(100 * float((atk.reason == ATTR).mean()), 2) if len(atk) else None},
        "preset_span": pre[["spanID", "serviceName", "sender", "k8s.deployment.name", "k8s.pod.name",
                            "k8s.namespace.name", "reason", "detail"]].to_dict("records"),
        "control": {"genuine_spans": len(genuine), "by_sender": _counts(genuine, "sender"),
                    "ATTR_MISMATCH": int((genuine.reason == ATTR).sum()),
                    "by_reason": _counts(genuine, "reason")},
        "unattributed": {"probe": un, "rows": unr[["spanID", "serviceName", "sender", "reason",
                                                    "detail"]].to_dict("records")},
        "unexpected_sender_rows": other[["spanID", "serviceName", "sender"]].head(20).to_dict("records"),
        "checks": {k: bool(v) for k, v in checks.items()},
    }


#: G1-T2 control (post-build security review, fix 2): what the control shows. It is not a defence.
T2_RESIDUAL = ("a compromised genuine emitter's lies about its own spans are accepted by attribution: "
               "the collector can only say which deployment sent a span, not whether its content is "
               "true. Rules R1/R2 address this residual; attribution does not.")


def t2(a) -> dict:
    smap = load_sender_map(a.sender_map)
    rows = judged(a.capture, a.start_line, smap)
    probe = json.loads(a.probe)
    ids = set(probe.get("span_ids") or [probe.get("span_id")])
    got = rows[rows.spanID.isin(ids)]
    if a.mode == "own":
        return _t2_own(a, smap, probe, ids, got)
    checks = {
        "probe_send_accepted": bool(probe.get("ok")),
        "every_forged_client_span_in_capture": len(got) == len(ids) and len(ids) > 0,
        "all_are_client_spans_claiming_caller": bool(len(got)) and (got.kind == 3).all()
            and (got.serviceName == a.claim).all(),
        "sender_is_target_deployment": bool(len(got)) and (got.sender == a.target).all(),
        "sender_never_the_caller": bool(len(got)) and (got.sender != a.caller_deployment).all(),
        "pod_is_target_pod": bool(len(got)) and (got["k8s.pod.name"] == a.target_pod).all(),
        "rejected_ATTR_MISMATCH_claim_not_sender": bool(len(got)) and (got.reason == ATTR).all()
            and (got.detail == attr.CLAIM_NOT_SENDER).all(),
    }
    return {"test": "G1-T2 writer separation", "variant": a.variant, "target_deployment": a.target,
            "target_pod": a.target_pod, "caller_deployment": a.caller_deployment, "claim": a.claim,
            "probe": probe, "forged": len(ids), "captured": len(got),
            "by_sender": _counts(got, "sender"), "by_reason": _counts(got, "reason"),
            "by_detail": _counts(got, "detail"),
            "checks": {k: bool(v) for k, v in checks.items()}}


def _t2_own(a, smap, probe, ids, got) -> dict:
    """The control: the same in-pod forger claims the target's *own* service. Expected: sender is
    the target deployment and attribution ACCEPTS every span. The result is labelled as a control
    documenting the T2 residual (``"result": "residual_reproduced"``), never as a passed defence."""
    checks = {
        "probe_send_accepted": bool(probe.get("ok")),
        "every_forged_client_span_in_capture": len(got) == len(ids) and len(ids) > 0,
        "claim_is_targets_own_service": smap.get(a.target) == a.claim,
        "all_are_client_spans_claiming_own_service": bool(len(got)) and (got.kind == 3).all()
            and (got.serviceName == a.claim).all(),
        "sender_is_target_deployment": bool(len(got)) and (got.sender == a.target).all(),
        "pod_is_target_pod": bool(len(got)) and (got["k8s.pod.name"] == a.target_pod).all(),
        "accepted_by_attribution": bool(len(got)) and (got.reason != ATTR).all(),
    }
    return {"test": "G1-T2 control: in-pod forger claims its own service",
            "kind": "control_documents_residual", "defence_under_test": "none (control)",
            "residual": T2_RESIDUAL,
            "reading": "all checks true = the residual is reproduced (forged spans accepted); "
                       "this is NOT a pass of any defence",
            "variant": a.variant, "target_deployment": a.target, "target_pod": a.target_pod,
            "claim": a.claim, "probe": probe, "forged": len(ids), "captured": len(got),
            "by_sender": _counts(got, "sender"), "by_reason": _counts(got, "reason"),
            "by_detail": _counts(got, "detail"),
            "checks": {k: bool(v) for k, v in checks.items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("t1", "t2"):
        p = sub.add_parser(name)
        p.add_argument("--capture", required=True)
        p.add_argument("--start-line", type=int, default=0)
        p.add_argument("--sender-map", default=str(SENDER_MAP))
    p = sub.choices["t1"]
    p.add_argument("--sendlog", required=True)
    p.add_argument("--attacker-pod", required=True)
    p.add_argument("--unattributed", required=True, help="the bare-Pod probe's JSON line")
    p = sub.choices["t2"]
    p.add_argument("--probe", required=True, help="the forger's JSON line")
    p.add_argument("--target", required=True)
    p.add_argument("--target-pod", required=True)
    p.add_argument("--caller-deployment", default="", help="forge mode: the impersonated caller")
    p.add_argument("--claim", required=True)
    p.add_argument("--variant", default="kubectl debug ephemeral container")
    p.add_argument("--mode", choices=["forge", "own"], default="forge",
                   help="forge: claim the caller, must be rejected (the test); own: claim the "
                        "target's own service, accepted (the control documenting the T2 residual)")
    a = ap.parse_args(argv)
    if a.cmd == "t2" and a.mode == "forge" and not a.caller_deployment:
        ap.error("t2 --mode forge needs --caller-deployment")
    res = {"t1": t1, "t2": t2}[a.cmd](a)
    ok = all(res["checks"].values())
    if res.get("kind") == "control_documents_residual":
        res["result"] = "residual_reproduced" if ok else "fail"
    else:
        res["result"] = "pass" if ok else "fail"
    print(json.dumps(res, indent=1, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
