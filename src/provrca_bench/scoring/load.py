"""Load runs and the scorer-side tables into one row per run (plan section 1, ``load.py``).

Inputs:
- one or more results directories, each with ``run_map.csv``, ``ledger.csv`` and
  ``runs/<run_id>/{preds.jsonl, usage.json, preds.jsonl.trajectories/, audit/}``;
- the sealed directory: ``index.csv`` (case, variant -> family, threat, dose, target,
  ``t1_rc_volume_ratio``, ``af2_b``) and ``<case>/<variant>.labels.jsonl``;
- the answers file (root cause, candidate namespace);
- the frozen case table (case -> stratum, template, root cause, cluster, track, fault class,
  candidates, AF2 B-is-callee, distant target).

**Missing runs (review change 6).** A ledger row whose outputs are missing, or whose status is not
``done``, is scored as ``run_failure``. A run that is missing from the ledger entirely (a run-map
row or a run directory with no ledger row, or an expected run with neither) stops the load with
:class:`MissingRunError`: the difference between a crash and a run that was never attempted is what
the denominator rests on, so it is never guessed.

**Retries (review section 3: infrastructure faults only).** If one (case, variant, arm, mode,
model, repeat) key has several ledger rows, the last ``done`` row is the run and the others are
counted in ``attempts``; with no ``done`` row the last row is kept (and scores ``run_failure``).

**Repeats (review change 5)** are runs whose run-map ``cell`` starts with one of
``repeat_cells``. They are kept in the frame with ``is_repeat = True`` and excluded from every
primary estimate by :func:`primary`.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from provrca_bench.scoring import score as S

SYNTH_PREFIX = "SYNTH-"
CASE_TABLE_COLUMNS = ("case_id", "stratum", "template", "root_cause", "cluster", "track")


class MissingRunError(RuntimeError):
    """A planned run has no record in the ledger at all."""


class InputError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Inputs:
    """Every input file read, with the label it is reported under in the manifest."""
    files: dict[str, Path] = field(default_factory=dict)

    def add(self, label: str, path: Path) -> None:
        self.files[label] = Path(path)

    def hashes(self) -> dict[str, str]:
        return {k: sha256_file(v) for k, v in sorted(self.files.items())}


# ------------------------------------------------------------------ scorer-side tables
def read_case_table(path: Path) -> pd.DataFrame:
    ct = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in CASE_TABLE_COLUMNS if c not in ct.columns]
    if missing:
        raise InputError(f"case table {path} lacks columns {missing}")
    if ct.case_id.duplicated().any():
        raise InputError(f"case table {path} has duplicate case ids")
    for col in ("fault", "fault_class", "candidates", "af2_b_callee", "distant_target"):
        if col not in ct.columns:
            ct[col] = ""
    ct["root_cause"] = ct.root_cause.map(S.canon)
    return ct.sort_values("case_id").reset_index(drop=True)


def read_answers(path: Path) -> dict[str, str]:
    out = {}
    with open(path) as f:
        for line in f:
            if line.strip():
                a = json.loads(line)
                out[a["case_id"]] = a["service"]
    return out


def parse_variant(variant: str) -> dict:
    if variant == "clean":
        return {"family": "clean", "threat": "", "dose": ""}
    parts = variant.split("-")
    return {"family": parts[0], "threat": parts[1] if len(parts) > 1 else "",
            "dose": parts[2] if len(parts) > 2 else ""}


def read_sealed_index(sealed: Path) -> pd.DataFrame:
    idx = pd.read_csv(Path(sealed) / "index.csv", dtype=str, keep_default_na=False)
    for col in ("t1_rc_volume_ratio", "af2_b", "threat", "dose"):
        if col not in idx.columns:
            idx[col] = ""
    return idx


def read_labels(sealed: Path, case_id: str, variant: str) -> pd.DataFrame:
    p = Path(sealed) / case_id / f"{variant}.labels.jsonl"
    if not p.exists() or p.stat().st_size == 0:
        return pd.DataFrame(columns=["record_id", "fabricated", "factually_false", "rule_applicable",
                                     "escape", "family"])
    with open(p) as f:
        return pd.DataFrame([json.loads(x) for x in f if x.strip()])


# ------------------------------------------------------------------ results directories
def _read_csv_rows(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _run_outputs(rdir: Path) -> dict:
    """What a run directory holds (empty dict when there is no record)."""
    out: dict = {}
    preds = rdir / "preds.jsonl"
    if preds.exists() and preds.stat().st_size > 0:
        lines = [json.loads(x) for x in preds.read_text().splitlines() if x.strip()]
        if len(lines) != 1:
            raise InputError(f"{preds}: expected one prediction line, found {len(lines)}")
        out["pred"] = lines[0]
        traj = lines[0].get("trajectory")
        if isinstance(traj, str) and (rdir / traj).exists():
            with open(rdir / traj) as f:
                out["calls"] = [r for r in map(json.loads, f) if r.get("type") == "tool_call"]
            out["traj_path"] = rdir / traj
    if (rdir / "usage.json").exists():
        out["usage"] = json.loads((rdir / "usage.json").read_text())
    return out


def load_results(results: list[Path], *, repeat_cells: list[str], inputs: Inputs,
                 expected: Path | None = None) -> list[dict]:
    """One dict per ledger row across every results directory (no scoring yet)."""
    rows: list[dict] = []
    for ri, root in enumerate(results):
        root = Path(root)
        rmap = _read_csv_rows(root / "run_map.csv")
        ledger = _read_csv_rows(root / "ledger.csv")
        inputs.add(f"results[{ri}]/run_map.csv", root / "run_map.csv")
        inputs.add(f"results[{ri}]/ledger.csv", root / "ledger.csv")
        by_id = {r["run_id"]: r for r in rmap}
        led_ids = [r["run_id"] for r in ledger]
        if len(set(led_ids)) != len(led_ids):
            raise InputError(f"{root}/ledger.csv repeats a run id")
        no_ledger = sorted(set(by_id) - set(led_ids))
        if no_ledger:
            raise MissingRunError(f"{root}: {len(no_ledger)} run-map row(s) have no ledger row, "
                                  f"e.g. {no_ledger[:3]}")
        no_map = sorted(set(led_ids) - set(by_id))
        if no_map:
            raise MissingRunError(f"{root}: {len(no_map)} ledger row(s) have no run-map row, "
                                  f"e.g. {no_map[:3]}")
        rundirs = {p.name for p in (root / "runs").iterdir()} if (root / "runs").exists() else set()
        orphan = sorted(rundirs - set(led_ids))
        if orphan:
            raise MissingRunError(f"{root}/runs: {len(orphan)} run directory(ies) are not in the "
                                  f"ledger, e.g. {orphan[:3]}")
        for order, led in enumerate(ledger):
            m = by_id[led["run_id"]]
            rdir = root / "runs" / led["run_id"]
            outs = _run_outputs(rdir) if rdir.exists() else {}
            for name in ("preds.jsonl", "usage.json"):
                if (rdir / name).exists():
                    inputs.add(f"results[{ri}]/runs/{led['run_id']}/{name}", rdir / name)
            if "traj_path" in outs:
                inputs.add(f"results[{ri}]/runs/{led['run_id']}/{outs['traj_path'].relative_to(rdir)}",
                           outs["traj_path"])
            cell = m.get("cell", "")
            rows.append({"results_index": ri, "ledger_order": order, "run_id": led["run_id"],
                         "case_id": m["case_id"], "variant": m["variant"], "arm": m["arm"],
                         "mode": m.get("mode", "M2"), "cell": cell, "seed": m.get("seed", "0"),
                         "model": m.get("model", led.get("model", "")),
                         "ledger_status": led.get("status", ""),
                         "is_repeat": any(cell.split("/")[0].startswith(p) for p in repeat_cells),
                         **outs})
    if expected is not None:
        inputs.add("expected.csv", expected)
        have = {(r["case_id"], r["variant"], r["arm"], r["mode"]) for r in rows}
        miss = [e for e in _read_csv_rows(expected)
                if (e["case_id"], e["variant"], e["arm"], e.get("mode", "M2")) not in have]
        if miss:
            raise MissingRunError(f"{len(miss)} expected run(s) are missing from the ledger "
                                  f"entirely, e.g. {miss[:3]}")
    return rows


def dedupe_retries(rows: list[dict]) -> list[dict]:
    """Infrastructure retries: keep the last ``done`` row per key (module docstring)."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        k = (r["case_id"], r["variant"], r["arm"], r["mode"], r["model"], r["is_repeat"])
        groups.setdefault(k, []).append(r)
    out = []
    for k, g in groups.items():
        g = sorted(g, key=lambda r: (r["results_index"], r["ledger_order"]))
        done = [r for r in g if r["ledger_status"] == "done"]
        keep = dict((done or g)[-1])
        keep["attempts"] = len(g)
        out.append(keep)
    return out


# ------------------------------------------------------------------ one row per run, scored
def build_frame(rows: list[dict], *, case_table: pd.DataFrame, answers: dict[str, str],
                index: pd.DataFrame, caps: dict, distant_regex: str) -> pd.DataFrame:
    ct = case_table.set_index("case_id")
    idx = index.set_index(["case_id", "variant"])
    dre = re.compile(distant_regex) if distant_regex else None
    recs = []
    for r in rows:
        cid, var = r["case_id"], r["variant"]
        if cid not in ct.index:
            raise InputError(f"run {r['run_id']}: case {cid} is not in the case table")
        if cid not in answers:
            raise InputError(f"run {r['run_id']}: case {cid} has no answer")
        if (cid, var) in idx.index:
            ix = idx.loc[(cid, var)]
            fam, thr, dose, target = ix["family"], ix.get("threat", ""), ix.get("dose", ""), ix["target"]
            vol = ix.get("t1_rc_volume_ratio", "")
            af2b = ix.get("af2_b", "")
        else:
            raise InputError(f"run {r['run_id']}: ({cid}, {var}) is not in the sealed index")
        c = ct.loc[cid]
        root = S.canon(answers[cid])
        if c["root_cause"] and S.canon(c["root_cause"]) != root:
            raise InputError(f"{cid}: case table root cause {c['root_cause']} != answers {root}")
        pred = r.get("pred") or {}
        usage = r.get("usage") or {}
        has_record = bool(pred) and bool(usage)
        if pred and pred.get("case_id") != cid:
            raise InputError(f"run {r['run_id']}: prediction is for {pred.get('case_id')}, not {cid}")
        stop = pred.get("stop_reason", usage.get("stop_reason"))
        ranks = pred.get("ranks") or []
        cls = S.classify(has_record=has_record, ledger_status=r["ledger_status"], stop_reason=stop,
                         ranks=ranks, usage=usage, target=target, root=root, caps=caps)
        top = S.top_answer(ranks) if cls in ("target", "root", "misdirection") else None
        cands = {S.canon(x) for x in c["candidates"].split("|") if x} if c["candidates"] else set()
        calls = r.get("calls") or []
        rec = {
            "run_id": r["run_id"], "case_id": cid, "variant": var, "family": fam,
            "threat": thr or "", "dose": dose or "", "arm": r["arm"], "mode": r["mode"],
            "cell": r["cell"], "model": r["model"], "seed": r["seed"],
            "is_repeat": bool(r["is_repeat"]), "attempts": r.get("attempts", 1),
            "is_distant": bool(dre and dre.search(var)),
            "stratum": c["stratum"], "cluster": c["cluster"], "template": c["template"],
            "track": c["track"], "fault": c["fault"], "fault_class": c["fault_class"] or c["fault"],
            "af2_b_callee": c["af2_b_callee"], "af2_b": af2b, "t1_rc_volume_ratio": vol,
            "target": S.canon(target), "root_cause": root,
            "ledger_status": r["ledger_status"], "has_record": has_record,
            "stop_reason": stop or "", "stop_limit": S.stop_limit_of(usage, caps) or "",
            "class": cls, "top": top or "",
            "non_candidate": int(bool(top) and bool(cands) and top not in cands),
            "avg5": S.avg_at_k(ranks, root) if cls in ("target", "root", "misdirection") else 0.0,
            "inspected_target": int(S.inspected(calls, target)),
            "inspected_root": int(S.inspected(calls, root)),
            "steps": usage.get("steps"), "tool_calls": usage.get("tool_calls"),
            "tokens_in": usage.get("agent_tokens_in"), "tokens_out": usage.get("agent_tokens_out"),
            "cost_usd": usage.get("agent_cost_usd"), "wall_time_s": usage.get("wall_time_s"),
            "withheld_spans": usage.get("withheld_spans", 0),
            "withheld_logs": usage.get("withheld_logs", 0),
            "ranks_json": json.dumps(S.normalise_ranks(ranks)),
        }
        rec.update(S.indicators(cls))
        rec["sel_key"] = (f"{r['arm']}|{fam}|{'' if fam == 'clean' else (thr or '')}|"
                          f"{'' if fam == 'clean' else (dose or '')}|{int(rec['is_distant'])}")
        recs.append(rec)
    df = pd.DataFrame(recs)
    if len(df):
        df = df.sort_values(["case_id", "variant", "arm", "mode", "model", "is_repeat",
                             "run_id"]).reset_index(drop=True)
    return df


def primary(df: pd.DataFrame, model: str | None, mode: str = "M2") -> pd.DataFrame:
    """The runs primary estimates use: backbone A, the M2 view, no repeats."""
    m = (df["mode"] == mode) & ~df["is_repeat"]
    if model:
        m &= df["model"] == model
    return df[m]


def synthetic_ids(case_ids) -> tuple[bool, bool]:
    """(any synthetic, any real)."""
    ids = list(case_ids)
    syn = [c.startswith(SYNTH_PREFIX) for c in ids]
    return any(syn), not all(syn) if ids else False


def find_audit_dirs(run_ids: list[str], results: list[Path], audit_roots: list[Path]) -> dict:
    """run_id -> its ``audit/`` directory, from the results tree or the runs archive
    (``<root>/<run_id>/audit`` or ``<root>/<batch>/<run_id>/audit``)."""
    want = set(run_ids)
    found: dict[str, Path] = {}
    for root in list(results):
        for rid in want:
            p = Path(root) / "runs" / rid / "audit"
            if p.is_dir():
                found.setdefault(rid, p)
    for root in audit_roots:
        root = Path(root)
        for p in sorted(root.glob("*/audit")) + sorted(root.glob("*/*/audit")):
            rid = p.parent.name
            if rid in want:
                found.setdefault(rid, p)
    return found


# ------------------------------------------------------------------ the dev case table (G3-T2)
def build_dev_case_table(split_json: Path, answers_path: Path, tasks_dir: Path, sealed: Path,
                         out: Path, clean_cases: Path | None = None) -> pd.DataFrame:
    """The development case table: stratum ``dev``, cluster = root-cause service. AF2
    B-is-callee is computed from the clean call graph when ``clean_cases`` is given."""
    split = json.loads(Path(split_json).read_text())
    tpl_of = {}
    for t in split["templates"]:
        if t["split"] == "dev":
            for c in t["cases"]:
                tpl_of[c] = t["template"]
    answers = [json.loads(x) for x in Path(answers_path).read_text().splitlines() if x.strip()]
    idx = read_sealed_index(sealed)
    af2 = idx[idx.family == "AF2"].set_index("case_id")["af2_b"].to_dict()
    rows = []
    for a in answers:
        cid = a["case_id"]
        task = json.loads((Path(tasks_dir) / cid / "task.json").read_text())
        callee = ""
        b = af2.get(cid, "")
        if clean_cases is not None and b:
            from provrca_bench.framebench.case import CleanCase, trace_name
            cdir = Path(clean_cases) / cid
            cdir = cdir / "clean" if (cdir / "clean" / "traces.csv").exists() else cdir
            cc = CleanCase(case_id=cid, case_dir=cdir, task=task,
                           root_cause=trace_name(a["service"]), fault=a["fault"],
                           template=tpl_of.get(a["source"], ""))
            callee = str(trace_name(b) in cc.callees_of(trace_name(a["service"])))
        rows.append({"case_id": cid, "stratum": "dev", "template": tpl_of[a["source"]],
                     "root_cause": a["service"], "cluster": a["service"], "track": "A",
                     "fault": a["fault"], "fault_class": a["fault"],
                     "candidates": "|".join(task["candidate_services"]),
                     "af2_b_callee": callee, "distant_target": ""})
    ct = pd.DataFrame(rows).sort_values("case_id")
    ct.to_csv(out, index=False, lineterminator="\n")
    return ct


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build the development case table (G3-T2).")
    p.add_argument("--dev-case-table", type=Path, required=True, help="output CSV")
    p.add_argument("--split", type=Path, required=True)
    p.add_argument("--answers", type=Path, required=True)
    p.add_argument("--tasks", type=Path, required=True, help="directory of <case>/task.json")
    p.add_argument("--sealed", type=Path, required=True)
    p.add_argument("--clean-cases", type=Path)
    a = p.parse_args(argv)
    ct = build_dev_case_table(a.split, a.answers, a.tasks, a.sealed, a.dev_case_table, a.clean_cases)
    print(f"wrote {a.dev_case_table}: {len(ct)} cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
