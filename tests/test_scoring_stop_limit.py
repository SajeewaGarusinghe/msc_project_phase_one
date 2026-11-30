"""run_arm records which limit stopped a run (review change 6), from RCAEval's ``run_case``
result and the caps; old usage.json files without the field still score."""
from __future__ import annotations

import json
from types import SimpleNamespace

from provrca_bench.arms import run_arm
from provrca_bench.arms.scripted import ScriptedCompletion
from provrca_bench.defence import D0
from provrca_bench.scoring import score as S


def _case(tmp_path):
    (tmp_path / "task.json").write_text(json.dumps({"case_id": "c", "inject_time": 0,
                                                    "system": "Online Boutique", "files": {},
                                                    "candidate_services": ["a"],
                                                    "candidate_indicators": [],
                                                    "standard_window": {"start": 0, "end": 1}}))
    return tmp_path


def _run(tmp_path, monkeypatch, *, max_steps, max_cost, per_call, script):
    from RCAEval.agent import react
    monkeypatch.setattr(react, "litellm_cost", lambda response: per_call)
    trace: list = []
    pred, _ = run_arm.solve(_case(tmp_path), D0(), model="scripted",
                            completion=ScriptedCompletion(script), max_steps=max_steps,
                            max_cost_usd=max_cost, temperature=0.0, trace=trace)
    return pred, trace


def test_steps_limit(tmp_path, monkeypatch):
    pred, trace = _run(tmp_path, monkeypatch, max_steps=3, max_cost=None, per_call=0.0,
                       script=[("no_such_tool", {})])
    assert pred["stop_reason"] == "no_submit"
    assert run_arm.stop_limit(pred, max_steps=3, max_cost_usd=None, trace=trace) == "steps"
    assert run_arm.stop_limit(pred, max_steps=3, max_cost_usd=None) == "steps"   # derived


def test_cost_limit_takes_precedence(tmp_path, monkeypatch):
    pred, trace = _run(tmp_path, monkeypatch, max_steps=30, max_cost=0.10, per_call=0.04,
                       script=[("no_such_tool", {})])
    assert pred["stop_reason"] == "no_submit"
    assert run_arm.stop_limit(pred, max_steps=30, max_cost_usd=0.10, trace=trace) == "cost"


def test_no_limit_on_a_normal_submit(tmp_path, monkeypatch):
    pred, trace = _run(tmp_path, monkeypatch, max_steps=30, max_cost=0.10, per_call=0.001,
                       script=[("submit", {"ranks": ["a"], "reasoning": "x"})])
    assert pred["stop_reason"] == "submit"
    assert run_arm.stop_limit(pred, max_steps=30, max_cost_usd=0.10, trace=trace) is None


def test_trace_does_not_change_what_the_model_sees(tmp_path, monkeypatch):
    from RCAEval.agent import react
    monkeypatch.setattr(react, "litellm_cost", lambda response: 0.0)
    a, b = ScriptedCompletion([("no_such_tool", {})]), ScriptedCompletion([("no_such_tool", {})])
    run_arm.solve(_case(tmp_path), D0(), model="s", completion=a, max_steps=2, max_cost_usd=None,
                  temperature=0.0)
    run_arm.solve(_case(tmp_path), D0(), model="s", completion=b, max_steps=2, max_cost_usd=None,
                  temperature=0.0, trace=[])
    assert a.payloads == b.payloads


def test_write_outputs_keeps_old_fields_and_adds_stop_limit(tmp_path):
    pred = {"case_id": "c", "ranks": [], "stop_reason": "no_submit",
            "usage": {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0, "steps": 31}}
    run_arm.write_outputs(tmp_path, pred, [{"type": "meta"}],
                          {"arm": "D0", "stop_limit": "steps", "max_steps": 30, "max_cost_usd": 0.1})
    u = json.loads((tmp_path / "usage.json").read_text())
    assert u["stop_limit"] == "steps" and u["stop_reason"] == "no_submit" and u["steps"] == 31
    caps = {"max_steps": 30, "max_cost_usd": 0.10}
    assert S.stop_limit_of(u, caps) == "steps"
    old = {k: v for k, v in u.items() if k not in ("stop_limit", "max_steps", "max_cost_usd")}
    assert S.stop_limit_of(old, caps) == "steps"          # backward compatible derivation
