"""Decision 3 (decisions log 2026-11-29, "Disk and socket faults"): every smoke and capture checks
that the fault *process ran*, never only that the chaos object applied.

On Chaos Mesh 2.8.8 a StressChaos with ``stressngStressors`` applied, reported AllInjected, and ran
nothing: its instance kept ``startTime`` 1970-01-01 and no process ``uid``. So, for a StressChaos:

* every instance must exist (one per injected container record);
* a CPU stressor (``stressors.cpu``) or ``stressngStressors`` needs ``startTime`` after 1970 and
  a ``uid``; a memory stressor (``stressors.memory``) needs ``memoryStartTime`` after 1970 and a
  ``memoryUid`` (chaos-daemon runs memory in a separate process, memStress).

A NetworkChaos has no process: it must report AllInjected with every record Injected (its effect
is checked by the smoke metrics). The scripted stress-ng injector (``trackb.inject_stressng``)
is checked through its own log: ``valid`` and a passed start check.

Every check also reports ``started`` (decisions log "Incident validity rules", decision 3: the
fault-process start, used as inject_time for all six types) and ``issued`` when known.

  python -m provrca_bench.trackb.fault_check chaos-status.json|injector.json [--issued EPOCH]
      -> JSON; exit 1 on fail
  python -m provrca_bench.trackb.fault_check --injector-exit injector.json
      -> exit 0 valid, 3 invalid (validity only), 1 not started / cleanup not verified
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

EPOCH0 = "1970-01-01T00:00:00Z"


def _started(t: str | None) -> bool:
    return bool(t) and not str(t).startswith("1970-")


def _epoch(t: str) -> float:
    return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()


def check_stresschaos(obj: dict) -> dict:
    spec, st = obj.get("spec", {}), obj.get("status", {}) or {}
    stressors = spec.get("stressors") or {}
    need_cpu = "cpu" in stressors or bool(spec.get("stressngStressors"))
    need_mem = "memory" in stressors
    inst = st.get("instances") or {}
    recs = (st.get("experiment") or {}).get("containerRecords") or []
    problems = []
    if not inst:
        problems.append("no instances in status (nothing was started)")
    if recs and len(inst) < len(recs):
        problems.append(f"{len(recs)} container records but {len(inst)} instances")
    per, starts = {}, []
    for key, v in inst.items():
        r = {}
        if need_cpu and _started(v.get("startTime")):
            starts.append(_epoch(v["startTime"]))
        if need_mem and _started(v.get("memoryStartTime")):
            starts.append(_epoch(v["memoryStartTime"]))
        if need_cpu:
            r["cpu_started"] = _started(v.get("startTime")) and bool(v.get("uid"))
            if not r["cpu_started"]:
                problems.append(f"{key}: startTime {v.get('startTime')!r}, uid {v.get('uid')!r} (stress process did not run)")
        if need_mem:
            r["memory_started"] = _started(v.get("memoryStartTime")) and bool(v.get("memoryUid"))
            if not r["memory_started"]:
                problems.append(f"{key}: memoryStartTime {v.get('memoryStartTime')!r}, memoryUid {v.get('memoryUid')!r} (memory stress did not run)")
        per[key] = r
    if not (need_cpu or need_mem):
        problems.append("StressChaos with no recognised stressor")
    return {"kind": "StressChaos", "result": "fail" if problems else "pass", "instances": per,
            "problems": problems, "started": min(starts) if starts and not problems else None,
            "started_definition": "StressChaos instance startTime (memoryStartTime for memory), earliest; 1 s resolution"}


def check_networkchaos(obj: dict) -> dict:
    st = obj.get("status", {}) or {}
    conds = {c.get("type"): c.get("status") for c in st.get("conditions") or []}
    recs = (st.get("experiment") or {}).get("containerRecords") or []
    problems = []
    if conds.get("AllInjected") != "True":
        problems.append(f"AllInjected is {conds.get('AllInjected')!r}")
    if not recs:
        problems.append("no records")
    problems += [f"{r.get('id')}: phase {r.get('phase')!r}" for r in recs if r.get("phase") != "Injected"]
    applied = [_epoch(e["timestamp"]) for r in recs for e in r.get("events") or []
               if e.get("operation") == "Apply" and e.get("type") == "Succeeded" and e.get("timestamp")]
    if not applied and not problems:
        problems.append("no Apply-succeeded event")
    return {"kind": "NetworkChaos", "result": "fail" if problems else "pass", "problems": problems,
            "started": min(applied) if applied and not problems else None,
            "started_definition": "NetworkChaos record event Apply/Succeeded, earliest; 1 s resolution"}


def check_injector(log: dict) -> dict:
    """the fault *process* check for the scripted injector (review of the increment 7 tooling, R2):
    it fails only when the fault did not start (start check) or its cleanup was not verified. The
    injector's other invalid reasons (target container change, `up`, collector lag, device check,
    a late start) are validity, carried as ``validity_reasons``: export_case.sh exits 3 on them
    (invalid, re-run once), never 1."""
    problems = []
    if not (log.get("start_check") or {}).get("passed"):
        problems.append("injector start check did not pass")
        problems += [f"injector invalid: {x}" for x in log.get("invalid_reasons") or []]
    if not (log.get("cleanup") or {}).get("verified"):
        problems.append("injector cleanup not verified")
    ep = log.get("epochs") or {}
    validity = [] if problems else list(log.get("invalid_reasons") or [])
    return {"kind": "inject_stressng", "result": "fail" if problems else "pass", "problems": problems,
            "validity_reasons": validity, "valid": not problems and not validity and bool(log.get("valid")),
            "started": ep.get("inject_time") if not problems else None, "issued": ep.get("exec_issued"),
            "nominal": ep.get("nominal"),
            "started_definition": "first stress-ng worker started (kernel start time)"}


def injector_exit_code(log: dict) -> int:
    """export_case.sh's classification of an injector run: 0 valid; 3 started and cleaned up but
    invalid (validity reasons; re-run once); 1 not started or cleanup not verified (stop)"""
    r = check_injector(log)
    if r["result"] != "pass":
        return 1
    return 0 if r["valid"] else 3


def check(obj: dict) -> dict:
    if obj.get("tool") == "inject_stressng":
        return check_injector(obj)
    kind = obj.get("kind")
    if kind == "StressChaos":
        return check_stresschaos(obj)
    if kind == "NetworkChaos":
        return check_networkchaos(obj)
    return {"kind": kind, "result": "fail", "problems": [f"unknown fault object kind {kind!r}"]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("status")
    ap.add_argument("--issued", type=float, help="when the fault was issued (kubectl apply), unix s")
    ap.add_argument("--injector-exit", action="store_true", help="exit 0/3/1 by injector_exit_code")
    a = ap.parse_args(argv)
    if a.injector_exit:
        log = json.loads(Path(a.status).read_text())
        rc = injector_exit_code(log)
        print(json.dumps({"exit": rc, **check_injector(log)}, indent=1))
        raise SystemExit(rc)
    r = check(json.loads(Path(a.status).read_text()))
    if a.issued is not None:
        r["issued"] = a.issued
    print(json.dumps(r, indent=1))
    raise SystemExit(0 if r["result"] == "pass" else 1)


if __name__ == "__main__":
    main()
