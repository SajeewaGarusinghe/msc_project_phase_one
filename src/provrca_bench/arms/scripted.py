"""A scripted completion: RCAEval's loop driven without a model (P4-T3, tests).

It issues a fixed sequence of tool calls (every tool, and per-service calls over every candidate
service), then submits, and records every ``completion(**kwargs)`` payload it receives. Two arms
whose payload lists are equal showed the model identical bytes at every step (senior review 28 Nov,
change 6): that, not equal predictions, is what "D1 = D0" means, because the model itself is not
deterministic at temperature 0 (G0).
"""
from __future__ import annotations

import json
from types import SimpleNamespace


def tool_script(services: list[str]) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = [("describe_case", {}), ("call_graph", {}), ("list_metrics", {})]
    calls += [("rank_anomalies", {"modality": m}) for m in ("metrics", "logs", "trace_latency", "trace_errors")]
    for s in services:
        calls += [("trace_summary", {"service": s}), ("search_logs", {"service": s, "limit": 50}),
                  ("list_metrics", {"service": s})]
    calls += [("search_logs", {"pattern": "error|fail|exception"}),
              ("submit", {"ranks": services[:3], "reasoning": "scripted"})]
    return calls


class ScriptedCompletion:
    def __init__(self, calls: list[tuple[str, dict]]):
        self.calls, self.i, self.payloads = calls, 0, []

    def __call__(self, **kwargs):
        self.payloads.append(json.dumps({k: kwargs.get(k) for k in ("messages", "tools", "tool_choice")},
                                        sort_keys=True, default=str))
        name, args = self.calls[min(self.i, len(self.calls) - 1)]
        self.i += 1
        tc = SimpleNamespace(id=f"call_{self.i}", type="function",
                             function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        msg = SimpleNamespace(content="", tool_calls=[tc])
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                               usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0))
