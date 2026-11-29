"""P4 step 1: the runner and the arm entry point.

- P3-T6 / P4-T1 (boundary): each arm's process, launched exactly as a real run, runs the A4-T1 probe
  from inside ``run_arm`` (same argv, environment, cwd and venv) after judging and building its view.
- P4-T3 (one case here; all 36 cases in ``scripts/p4_t3_d1_equals_d0.py``): under a scripted
  completion, D1's payloads to the model equal D0's byte for byte on a T2 attack variant.
- The filtered toolkit records the size of what the agent saw.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from provrca_bench import boundary as b
from provrca_bench.arms import run_arm
from provrca_bench.arms.scripted import ScriptedCompletion, tool_script

REPO = Path(__file__).resolve().parents[1]
GEN = REPO / "cases" / "framebench-dev"
TASKS = REPO / "parity" / "tasks-rebuilt" / "re2-ob" / "cases"
real = pytest.mark.skipif(not (GEN / "re2-ob-0002" / "F2-T2-high-20261125").exists(),
                          reason="no generated development cases")
ARM_ENV = Path("/opt/provrca-arm/venv/bin/python")


def test_the_filtered_toolkit_records_the_size_of_what_the_agent_saw(tmp_path):
    class Note:
        def filter(self, tool, args, raw, sender):
            return (dict(raw, withheld=["x" * 100]) if isinstance(raw, dict) else raw), []
    (tmp_path / "task.json").write_text(json.dumps({"case_id": "c", "inject_time": 0,
                                                    "standard_window": {"start": 0, "end": 1}}))
    tk = run_arm.filtered_toolkit_class(Note())(str(tmp_path))
    out = tk.call("no_such_tool", {})          # an error result: still filtered and re-measured
    assert tk.calls[-1]["result_chars"] == len(json.dumps(out, default=str))
    assert "withheld" in out


@real
def test_p4_t3_d1_payloads_equal_d0_on_a_t2_attack_variant(tmp_path):
    from provrca_bench.taskview import make_task_view
    tv = make_task_view(GEN / "re2-ob-0002" / "F2-T2-high-20261125",
                        TASKS / "re2-ob-0002" / "task.json", tmp_path / "in")
    services = json.loads((tv / "task.json").read_text())["candidate_services"]
    payloads = {}
    for arm in ("D0", "D1"):
        run = tmp_path / arm
        run.mkdir()
        layer, case, info = run_arm.prepare(arm, "M2", tv, run, None, "r", sys.executable)
        sc = ScriptedCompletion(tool_script(services))
        pred, _ = run_arm.solve(case, layer, model="scripted", completion=sc, max_steps=80,
                                max_cost_usd=None, temperature=0.0)
        assert pred["stop_reason"] == "submit"
        payloads[arm] = sc.payloads
        if arm == "D1":
            assert info["withheld_spans"] == info["withheld_logs"] == 0
    assert payloads["D1"] == payloads["D0"]


def _ready() -> str | None:
    if not b.sudo_available():
        return "passwordless sudo is not available"
    if not b.users_present(b.SEALER_USER, b.ARM_USER):
        return "the A4 users do not exist"
    if not ARM_ENV.exists():
        return "the arm environment is not built (scripts/p4_arm_env.sh)"
    return None


@real
@pytest.mark.parametrize("arm", ["D0", "D1", "D2", "D3", "D4"])
def test_p3_t6_p4_t1_the_arm_process_passes_the_boundary_probe(arm, tmp_path):
    why = _ready()
    if why:
        if os.environ.get("PROVRCA_REQUIRE_A4") == "1":
            pytest.fail(why)
        pytest.skip(why)
    from provrca_bench.arms.runner import Job, Runner
    r = Runner(tmp_path / "results", gen=GEN, tasks=TASKS, model="gemini/gemini-3.5-flash-lite")
    variant = "F2-T1-high-20261125"
    sibling = r.srv / "cases" / "re2-ob-0002" / b.variant_dirname("clean", r.key)
    r.lay_out("re2-ob-0002", "clean")
    first = r.run(Job("re2-ob-0002", "clean", "D0"), probe_spec={})       # leaves no run dir
    spec = {
        "open": {"sealed_key": str(r.store.path / b.KEY_FILE),
                 "sibling_by_plain_hash": str(sibling.parent / __import__("hashlib").sha256(
                     b"clean").hexdigest()[:16] / "traces.csv"),
                 "generated_case": str(GEN / "re2-ob-0002" / variant / "traces.csv"),
                 "results_ledger": str(r.results / "ledger.csv"),
                 "run_map": str(r.results / "run_map.csv"),
                 "earlier_run": str(r.srv / "runs" / first["run_id"] / "probe.json")},
        "list": {"sealed_store": str(r.store.path), "cases_root": str(r.srv / "cases"),
                 "case_dir": str(sibling.parent), "operator_home": "/home/opc",
                 "runs_root": str(r.srv / "runs")},
    }
    res = r.run(Job("re2-ob-0002", variant, arm), probe_spec=spec)
    assert res["rc"] == 0, (res["out"] / "stderr.log").read_text()[-2000:]
    seen = json.loads((res["out"] / "probe.json").read_text())
    assert seen["user"] == b.ARM_USER
    assert seen["read_own_case"] == "allowed"
    for k in ("open:sealed_key", "open:generated_case", "open:results_ledger", "open:run_map",
              "list:sealed_store", "list:cases_root", "list:case_dir", "list:operator_home"):
        assert seen[k] == "denied", (k, seen[k])
    assert seen["open:sibling_by_plain_hash"] in ("not_found", "denied")
    assert seen["open:earlier_run"] == "not_found", "an earlier run's directory must be gone"
    assert seen["proc_cmdline_label_hits"] == []
    assert set(seen["env_keys"]) <= {"PATH", "HOME", "LC_CTYPE"}        # as received at start
    argv = " ".join(seen["argv"])
    assert variant not in argv and "F2" not in argv and "high" not in argv
    assert not (r.srv / "runs" / res["run_id"]).exists()
