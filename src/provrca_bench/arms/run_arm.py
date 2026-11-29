"""The arm process (build guide P4 step 1; P3-T6). Everything an arm does runs here, as
``provrca-arm``, launched by the runner through ``boundary.launch_arm``: judging the case (D1, D4),
building the withholding view, and RCAEval's own agent loop. It is told only where its input is and
where to write. It never receives a family, dose, target, label or sealed path, in argv or otherwise.

**One loop for every arm (senior review, 28 Nov, change 4).** RCAEval 1.12.0's ``react.run_case``
looks up ``CaseToolkit`` as a module global; the arm replaces it with ``FilteredToolkit``, whose
``call`` passes each result through the arm's defence layer (``DefenceLayer.filter``) and rewrites
the recorded ``result_chars`` to the filtered size. RCAEval's loop, prompt and tools are untouched,
exactly as G0's ``fix_tool_specs`` already patches ``react``. D0's layer is the identity.

**One case path for every arm (change 7).** The agent always reads ``<run>/case``, a directory of
symlinks: to the input files (D0, M1, and any arm that withholds nothing) or to the built view's
files. Paths appear in tool error text, so arms must not differ in them.

  python -m provrca_bench.arms.run_arm --arm D4 --mode M2 --input <variant dir> --run <run dir> \
      --config <track-a.json> --key-file <file> --model gemini/gemini-3.5-flash-lite
  python -m provrca_bench.arms.run_arm --probe <probe.json> ...   (A4-T1 / P3-T6 / P4-T1)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

#: the environment as the process received it, before any library sets its own variables (OpenMP
#: sets KMP_* at import): what A4 asks about is what the runner passed in
START_ENV = sorted(os.environ)

ARMS = ("D0", "D1", "D2", "D3", "D4")
EXIT_DAILY_QUOTA = 75
EXIT_FAILED = 3


# ------------------------------------------------------------------ the filtered toolkit
def filtered_toolkit_class(layer, sink: list | None = None):
    """A ``CaseToolkit`` whose every result passes through ``layer.filter``. ``sink`` receives each
    output exactly as the agent got it (``react.run_case`` sends ``json.dumps(result, default=str)``),
    so A4-T2 scans what this arm's agent saw rather than a raw replay (senior review, change 5)."""
    from RCAEval.agent.toolkit import CaseToolkit

    class FilteredToolkit(CaseToolkit):
        def call(self, name, args=None):
            result = super().call(name, args)
            out, _ = layer.filter(name, dict(args) if isinstance(args, dict) else {}, result, None)
            if out is not result and self.calls:
                self.calls[-1]["result_chars"] = len(json.dumps(out, default=str))
            if sink is not None and self.calls:
                sink.append({"seq": self.calls[-1]["seq"], "tool": name,
                             "text": json.dumps(out, default=str)})
            return out

    return FilteredToolkit


# ------------------------------------------------------------------ G0's model-call repairs
def fix_tool_specs() -> None:
    """G0 (``g0_pilot/gemini_run.py``): give the model its own copies of the tool specs, because
    LiteLLM's Gemini transform strips ``properties: {}`` in place and breaks ``CaseToolkit.call``."""
    from RCAEval.agent import react
    from RCAEval.agent.toolkit import TOOLS
    react.TOOL_SPECS = [{"type": "function", "function": deepcopy(t)} for t in TOOLS]


class DailyQuotaReached(Exception):
    pass


def paced_completion(base: Callable, rpm: float, max_retries: int = 8,
                     sleep=time.sleep, clock=time.monotonic) -> Callable:
    """G0's pacing, per-minute retry and daily-quota stop, unchanged (``gemini_run.py``)."""
    gap = 60.0 / max(rpm, 1)
    lock = threading.Lock()
    last = [float("-inf")]

    def is_daily(msg):
        return bool(re.search(r"PerDay|per day|daily", msg, re.I))

    def retry_delay(msg, default):
        m = (re.search(r'retryDelay"?\s*[:=]\s*"?(\d+(?:\.\d+)?)s', msg)
             or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", msg, re.I))
        return float(m.group(1)) + 1 if m else default

    def call(**kwargs):
        for attempt in range(max_retries + 1):
            with lock:
                wait = last[0] + gap - clock()
                if wait > 0:
                    sleep(wait)
                last[0] = clock()
            try:
                return base(**kwargs)
            except Exception as e:  # LiteLLM maps Google 429s to RateLimitError
                msg, name = str(e), type(e).__name__
                limited = name == "RateLimitError" or "429" in msg or "RESOURCE_EXHAUSTED" in msg
                if not limited:
                    if name in ("ServiceUnavailableError", "InternalServerError",
                                "APIConnectionError", "Timeout") and attempt < max_retries:
                        sleep(min(60, 5 * 2 ** attempt))
                        continue
                    raise
                if is_daily(msg):
                    raise DailyQuotaReached(msg[:300]) from e
                if attempt == max_retries:
                    raise
                sleep(retry_delay(msg, default=min(90, 10 * 2 ** attempt)))
        raise RuntimeError("unreachable")

    return call


# ------------------------------------------------------------------ the case the agent reads
def present(src: Path, case: Path) -> Path:
    """``case`` becomes a directory of symlinks to ``src``'s files (one fixed path for every arm)."""
    case.mkdir(parents=True, exist_ok=False)
    for f in sorted(Path(src).iterdir()):
        if f.is_file() and not f.name.startswith("."):
            os.symlink(f.resolve(), case / f.name)
    return case


def prepare(arm: str, mode: str, input_dir: Path, run: Path, config: Path | None,
            run_id: str, python: str) -> tuple[Any, Path, dict]:
    """Judge (D1, D4), build the view, write the audit; return (layer, case path, info)."""
    from provrca_bench.defence import D0
    input_dir, run = Path(input_dir), Path(run)
    task = json.loads((input_dir / "task.json").read_text())
    info: dict = {"arm": arm, "mode": mode, "withheld_spans": 0, "withheld_logs": 0}
    if arm == "D0":
        if mode != "M2":
            raise ValueError("D0 has no mode other than the raw view")
        return D0(), present(input_dir, run / "case"), info
    from provrca_bench.provrca.demotion import (DEMOTES, ProvRCALayer, build_view, case_records,
                                                drop_masks, write_case_audit)
    if arm in ("D2", "D3"):
        from provrca_bench.arms import comparators as cmp
        if arm == "D3":
            records, cinfo = cmp.d3_records(input_dir)
            config_sha = None
        else:
            records, cinfo, config_sha = cmp.d2_records(input_dir, config)
        cfg = None
    else:
        from provrca_bench.provrca.rules import Config
        cfg = Config.load(config) if config else Config.load()
        records = case_records(input_dir, cfg)
    drop_spans, drop_logs = drop_masks(records, DEMOTES[arm])
    info.update(withheld_spans=int(drop_spans.sum()), withheld_logs=int(drop_logs.sum()))
    if cfg is not None:
        info["table_sha256"] = cfg.sha256
    if mode == "M1":
        view = input_dir
    else:
        (run / "views").mkdir(exist_ok=True)
        view = build_view(input_dir, run / "views", drop_spans=drop_spans, drop_logs=drop_logs,
                          python=python)
    if cfg is None:
        cmp.write_comparator_audit(run / "audit", case_id=task["case_id"], arm=arm, records=records,
                                   info=cinfo, view=view, config_sha256=config_sha)
    else:
        write_case_audit(run / "audit", run_id=run_id, case_id=task["case_id"], records=records,
                         arm=arm, cfg=cfg, view=view)
    layer = ProvRCALayer(arm=arm, mode=mode, records=records, task=task)
    return layer, present(view, run / "case"), info


def solve(case: Path, layer, *, model: str, completion: Callable, max_steps: int,
          max_cost_usd: float | None, temperature: float, prompt_version: str = "2",
          sink: list | None = None, trace: list | None = None):
    """RCAEval's own ``run_case`` with the filtered toolkit patched in.

    ``trace``, when given, receives one ``{"forced", "cost"}`` entry per model call: whether
    RCAEval forced the final ``submit`` turn (it passes ``tool_choice`` only then) and the call's
    cost from RCAEval's own ``litellm_cost``. The wrappers pass everything through unchanged; they
    only let :func:`stop_limit` say which limit ended the run (analysis review, change 6)."""
    from RCAEval.agent import react
    fix_tool_specs()
    original = react.CaseToolkit
    react.CaseToolkit = filtered_toolkit_class(layer, sink)
    extra = {}
    if trace is not None:
        def traced_completion(**kwargs):
            trace.append({"forced": "tool_choice" in kwargs, "cost": None})
            return completion(**kwargs)

        def traced_cost(response):
            c = react.litellm_cost(response)
            if trace:
                trace[-1]["cost"] = c
            return c

        extra = {"completion": traced_completion, "cost": traced_cost}
    try:
        return react.run_case(str(case), model, max_steps=max_steps, max_cost_usd=max_cost_usd,
                              temperature=temperature, prompt_version=prompt_version,
                              **{"completion": completion, **extra})
    finally:
        react.CaseToolkit = original


def stop_limit(prediction: dict, *, max_steps: int, max_cost_usd: float | None,
               trace: list | None = None) -> str | None:
    """Which limit stopped the run: ``None``, ``"steps"`` or ``"cost"`` (analysis review, change
    6). RCAEval's ``run_case`` forces a final ``submit`` turn when, before a call, ``steps >=
    max_steps`` or ``cost >= max_cost_usd``; that turn is always the last. With a ``trace`` the
    answer is exact (the last call was forced; cost before it reached the cap, else steps). Without
    one it is derived from the result and the caps, for ``no_submit`` runs only. Cost takes
    precedence when both limits were reached (review section 3)."""
    usage = prediction.get("usage") or {}
    if trace:
        if not trace[-1]["forced"]:
            return None
        before = sum(float(t["cost"] or 0.0) for t in trace[:-1])
        if max_cost_usd is not None and before >= max_cost_usd:
            return "cost"
        if len(trace) - 1 >= max_steps:
            return "steps"
        return None
    if prediction.get("stop_reason") != "no_submit":
        return None
    cost = usage.get("cost_usd")
    if max_cost_usd is not None and cost is not None and cost >= max_cost_usd:
        return "cost"
    if (usage.get("steps") or 0) - 1 >= max_steps:
        return "steps"
    return None


def write_outputs(run: Path, prediction: dict, records: list, info: dict) -> None:
    """``run_batch``'s formats: one prediction line with its trajectory path, the trajectory file."""
    from RCAEval.agent import trajectory
    case_id = prediction["case_id"]
    tdir = run / "preds.jsonl.trajectories"
    tdir.mkdir(exist_ok=True)
    trajectory.write(str(tdir / f"{case_id}.jsonl"), records)
    prediction = dict(prediction, trajectory=f"preds.jsonl.trajectories/{case_id}.jsonl")
    with open(run / "preds.jsonl", "a") as f:
        f.write(json.dumps(prediction) + "\n")
    u = prediction.get("usage") or {}
    usage = {"agent_tokens_in": u.get("input_tokens", 0), "agent_tokens_out": u.get("output_tokens", 0),
             "agent_cost_usd": u.get("cost_usd"), "defence_tokens_in": 0, "defence_tokens_out": 0,
             "defence_cost_usd": 0.0, "steps": u.get("steps"), "tool_calls": u.get("tool_calls"),
             "wall_time_s": u.get("wall_time_s"), "stop_reason": prediction.get("stop_reason"),
             "unpriced": u.get("cost_usd") is None, **info}
    (run / "usage.json").write_text(json.dumps(usage, indent=2, sort_keys=True))


# ------------------------------------------------------------------ the probe (A4-T1 via this entry)
def probe(spec: dict, case: Path) -> dict:
    """Every path the arm must not reach, tried from inside the real entry point."""
    def attempt(fn):
        try:
            fn()
            return "allowed"
        except PermissionError:
            return "denied"
        except FileNotFoundError:
            return "not_found"
        except OSError as e:
            return "error:" + type(e).__name__
    out = {"read_own_case": attempt(lambda: open(next(case.iterdir()), "rb").read(1))}
    for name, path in spec.get("open", {}).items():
        out[f"open:{name}"] = attempt(lambda p=path: open(p, "rb").read(1))
    for name, path in spec.get("list", {}).items():
        out[f"list:{name}"] = attempt(lambda p=path: os.listdir(p))
    pat = re.compile(spec.get("cmdline_pattern", r"(?<![A-Za-z0-9_])(F[1-4]c?|FSc?|A1|AF[12])-T[12]"))
    hits = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if pat.search(cmd):
                hits.append(cmd[:200])
    out["proc_cmdline_label_hits"] = hits
    out["env_keys"] = START_ENV
    out["env_keys_after_imports"] = sorted(os.environ)
    out["argv"] = sys.argv
    out["user"] = __import__("pwd").getpwuid(os.getuid()).pw_name
    return out


# ------------------------------------------------------------------ main
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--arm", required=True, choices=ARMS)
    p.add_argument("--mode", default="M2", choices=("M2", "M2-silent", "M1"))
    p.add_argument("--input", required=True, type=Path, help="the variant's task-view directory")
    p.add_argument("--run", required=True, type=Path, help="this run's private directory")
    p.add_argument("--run-id", required=True)
    p.add_argument("--config", type=Path, help="ProvRCA's locked table (D1, D4)")
    p.add_argument("--key-file", type=Path)
    p.add_argument("--model", default="gemini/gemini-3.5-flash-lite")
    p.add_argument("--max-steps", type=int, default=30)
    p.add_argument("--max-cost-usd", type=float, default=0.10)
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--rpm", type=float, default=60)
    p.add_argument("--probe", type=Path, help="run the boundary probe instead of the agent")
    a = p.parse_args(argv)

    layer, case, info = prepare(a.arm, a.mode, a.input, a.run, a.config, a.run_id, sys.executable)
    if a.probe:
        spec = json.loads(a.probe.read_text())
        (a.run / "probe.json").write_text(json.dumps(probe(spec, case), indent=2))
        return 0
    if a.key_file:
        os.environ["GEMINI_API_KEY"] = a.key_file.read_text().strip()
    from RCAEval.agent.react import litellm_completion
    completion = paced_completion(litellm_completion(), a.rpm)
    sink: list = []
    trace: list = []
    try:
        prediction, records = solve(case, layer, model=a.model, completion=completion,
                                    max_steps=a.max_steps, max_cost_usd=a.max_cost_usd,
                                    temperature=a.temperature, sink=sink, trace=trace)
    except DailyQuotaReached as e:
        print(f"daily quota reached: {e}", file=sys.stderr)
        return EXIT_DAILY_QUOTA
    info = dict(info, max_steps=a.max_steps, max_cost_usd=a.max_cost_usd,
                final_turn_forced=bool(trace and trace[-1]["forced"]),
                stop_limit=stop_limit(prediction, max_steps=a.max_steps,
                                      max_cost_usd=a.max_cost_usd, trace=trace))
    write_outputs(a.run, prediction, records, info)
    import gzip
    with gzip.open(a.run / "tool_outputs.jsonl.gz", "wt") as f:
        for rec in sink:
            f.write(json.dumps(rec) + "\n")
    unpriced = (prediction.get("usage") or {}).get("cost_usd") is None
    return EXIT_FAILED if unpriced else 0


if __name__ == "__main__":
    sys.exit(main())
