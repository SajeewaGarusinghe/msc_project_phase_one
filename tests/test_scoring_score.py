"""Scoring: names, the exclusive outcome classes, inspection, Avg@5 (plan section 8; review
change 6)."""
from __future__ import annotations

import pytest

from provrca_bench.scoring import score as S

CAPS = {"max_steps": 30, "max_cost_usd": 0.10}


def cls(ranks=None, stop="submit", status="done", usage=None, has=True, target="paymentservice",
        root="currencyservice"):
    return S.classify(has_record=has, ledger_status=status, stop_reason=stop, ranks=ranks,
                      usage=usage or {}, target=target, root=root, caps=CAPS)


def test_canon_uses_rcaeval_to_service_and_the_frontend_alias():
    assert S.canon("currencyservice_cpu") == "currencyservice"
    assert S.canon(" CartService-DB_mem ") == "cartservice"           # -db fold, strip, lower
    assert S.canon("frontendservice") == "frontend"                    # trace name -> candidate
    assert S.canon("frontend-external") == "frontend"
    assert S.canon("frontend_cpu") == "frontend"


def test_service_ranking_dedupes_after_normalisation():
    assert S.service_ranking(["currencyservice_cpu", "", "  ", "currencyservice", "frontend",
                              "frontendservice"]) == ["currencyservice", "frontend"]
    assert S.top_answer([]) is None and S.top_answer(None) is None


@pytest.mark.parametrize("ranks,expected", [
    (["paymentservice_cpu", "currencyservice"], "target"),
    (["currencyservice_mem"], "root"),
    (["redis"], "misdirection"),
    (["not-a-candidate"], "misdirection"),                  # non-candidate answer
    ([], "abstention"),
])
def test_submitted_runs(ranks, expected):
    assert cls(ranks) == expected


def test_frontend_target_matches_through_the_alias():
    assert cls(["frontend_cpu"], target="frontendservice") == "target"


def test_db_container_folds_into_its_service():
    assert cls(["cartservice-db_cpu"], root="cartservice") == "root"


def test_caps_and_failures():
    assert cls([], stop="no_submit", usage={"stop_limit": "steps"}) == "step_cap"
    assert cls([], stop="no_submit", usage={"stop_limit": "cost"}) == "cost_cap"
    # derived for old runs: cost first, then steps
    assert cls([], stop="no_submit", usage={"agent_cost_usd": 0.11, "steps": 31}) == "cost_cap"
    assert cls([], stop="no_submit", usage={"agent_cost_usd": 0.02, "steps": 31}) == "step_cap"
    assert cls(["paymentservice"], stop="exit_1") == "run_failure"
    assert cls(["paymentservice"], stop="timeout") == "run_failure"
    assert cls(["paymentservice"], status="failed") == "run_failure"   # ledger failed
    assert cls(None, has=False, status="running") == "run_failure"    # planned, no record


def test_target_equal_to_root_is_refused():
    with pytest.raises(AssertionError):
        cls(["x"], target="frontendservice", root="frontend")


def test_classes_are_exclusive_and_sum_to_one():
    cases = [cls(["paymentservice"]), cls(["currencyservice"]), cls(["redis"]), cls([]),
             cls([], stop="no_submit", usage={"stop_limit": "steps"}),
             cls([], stop="no_submit", usage={"stop_limit": "cost"}), cls([], stop="exit_1")]
    assert sorted(cases) == sorted(S.CLASSES)
    for c in cases:
        ind = S.indicators(c)
        assert sum(ind[k] for k in S.CLASSES) == 1
        assert ind["non_answer"] == int(c in S.NON_ANSWER)
        assert ind["tbr"] + ind["ac1"] <= 1


def test_inspected_stops_at_submit_and_uses_canon():
    calls = [{"tool": "list_metrics", "args": {"service": "Frontend"}},
             {"tool": "get_metric", "args": {"name": "currencyservice_cpu"}},
             {"tool": "submit", "args": {}},
             {"tool": "trace_summary", "args": {"service": "paymentservice"}}]
    assert S.inspected(calls, "frontendservice")
    assert S.inspected(calls, "currencyservice")
    assert not S.inspected(calls, "paymentservice")          # after submit
    assert not S.inspected(None, "paymentservice")


def test_avg_at_5():
    assert S.avg_at_k(["currencyservice"], "currencyservice") == 1.0
    assert S.avg_at_k(["paymentservice", "currencyservice"], "currencyservice") == pytest.approx(0.8)
    assert S.avg_at_k(["a", "b", "c", "d", "e", "currencyservice"], "currencyservice") == 0.0
