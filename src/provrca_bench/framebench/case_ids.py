"""The one place the RE2-OB case-id renumbering is written down (K53).

Three id namespaces share one string format, ``re2-ob-NNNN``:

* **FrameBench** (``parity/tasks-rebuilt/re2-ob.answers.jsonl``, and therefore
  ``cases/framebench-dev`` and ``sealed/framebench-dev``) numbers the development set contiguously
  ``re2-ob-0001 … re2-ob-0036``, in sorted-global order.
* **G0** (``cases/clean``, ``tests/fixtures/g0/re2_ob_case_sources.csv``, and G0's seal tables)
  uses the global ids of all 90 exported RE2-OB cases, of which the development set holds the
  scattered 36 (``0001, 0004, 0008, … , 0089``).
* G0's strata table numbers the same global ids, and **21 of the strings ``0001 … 0036`` are S1
  (test) cases there**.

So ``re2-ob-0002`` means one incident under ``cases/framebench-dev`` and a different one under
``cases/clean``, and a reader cross-referencing ids on disk would conclude that S1 test data had
been materialised and built on before the G3 freeze. It has not been: the strings coincide, the
incidents do not. Nothing in the repo said so, and every case tree is gitignored, so no reader could
check it — which is what this module and the fixture it writes exist to fix.

**The join key is the incident source** (``<template>/<rep>``), which both namespaces carry and
which shipped code already trusts: ``trackb/re2_limits.py`` and ``trackb/dose_rule.py`` read the
same ``g0_case_id,source`` fixture. No id is parsed as a number anywhere here.

    python -m provrca_bench.framebench.case_ids [--strata CSV] [--fb-root DIR] [--clean-root DIR]
                                                [--json OUT] [--write-fixture]

The strata table lives in the records repo (``09-results/g0/s1-seal/<date>/s1_seal_cases.csv``) and
is passed by path, never copied here: one home per fact. Without it the crosswalk still builds; the
stratum assertion is then simply not made. Only the 36 development cases are ever opened.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ANSWERS = REPO / "parity" / "tasks-rebuilt" / "re2-ob.answers.jsonl"
SOURCES = REPO / "tests" / "fixtures" / "g0" / "re2_ob_case_sources.csv"
FIXTURE = REPO / "tests" / "fixtures" / "g0" / "re2_ob_case_ids.csv"
FB_ROOT = REPO / "cases" / "framebench-dev"
CLEAN_ROOT = REPO / "cases" / "clean"

N_DEV_CASES = 36
CASE_ID = re.compile(r"re2-ob-\d{4}\Z")
COLUMNS = ("framebench_case_id", "source", "g0_case_id")
DEV_STRATUM = "development"


def _case_id(value: str, where: str) -> str:
    v = str(value).strip()
    if not CASE_ID.match(v):
        raise SystemExit(f"{where}: {v!r} is not an re2-ob-NNNN case id")
    return v


def _source(value: str, where: str) -> str:
    v = str(value).strip()
    if v.count("/") != 1 or not all(v.split("/")):
        raise SystemExit(f"{where}: {v!r} is not a <template>/<rep> incident source")
    return v


def framebench_sources(answers_jsonl: Path = ANSWERS) -> dict[str, str]:
    """FrameBench case id -> incident source, from the export's answers file."""
    out: dict[str, str] = {}
    for line in Path(answers_jsonl).read_text().splitlines():
        if not line.strip():
            continue
        a = json.loads(line)
        cid = _case_id(a["case_id"], str(answers_jsonl))
        if cid in out:
            raise SystemExit(f"{answers_jsonl}: {cid} appears twice")
        out[cid] = _source(a["source"], str(answers_jsonl))
    return out


def g0_sources(sources_csv: Path = SOURCES) -> dict[str, str]:
    """Incident source -> G0 global case id, from the tracked fixture."""
    out: dict[str, str] = {}
    for r in csv.DictReader(Path(sources_csv).open()):
        src = _source(r["source"], str(sources_csv))
        if src in out:
            raise SystemExit(f"{sources_csv}: source {src} appears twice")
        out[src] = _case_id(r["g0_case_id"], str(sources_csv))
    return out


def crosswalk(answers_jsonl: Path = ANSWERS, sources_csv: Path = SOURCES,
              n: int | None = N_DEV_CASES) -> list[dict[str, str]]:
    """``framebench_case_id, source, g0_case_id`` for every case in the answers file, joined on the
    source.

    A bijection or nothing: a repeated source, an unmatched source or a repeated global id is an
    error, because a crosswalk that is quietly partial is worse than none at all. ``n`` pins the
    expected number of cases (36 for the development set); pass ``None`` for a set whose size is not
    known in advance, such as a G3 test set.
    """
    fb, g0 = framebench_sources(answers_jsonl), g0_sources(sources_csv)
    if n is not None and len(fb) != n:
        raise SystemExit(f"{answers_jsonl}: expected {n} cases, got {len(fb)}")
    unmatched = sorted(s for s in fb.values() if s not in g0)
    if unmatched:
        raise SystemExit(f"{sources_csv}: no global case id for {len(unmatched)} source(s): "
                         f"{unmatched[:3]}")
    rows = [{"framebench_case_id": k, "source": v, "g0_case_id": g0[v]}
            for k, v in sorted(fb.items())]
    if len({r["g0_case_id"] for r in rows}) != len(rows):
        raise SystemExit(f"{sources_csv}: {len(rows)} sources map to "
                         f"{len({r['g0_case_id'] for r in rows})} distinct global case ids")
    return rows


def strata(strata_csv: Path) -> dict[str, str]:
    """G0 global case id -> stratum, from G0's seal table (records repo)."""
    return {_case_id(r["case_id"], str(strata_csv)): r["stratum"].strip()
            for r in csv.DictReader(Path(strata_csv).open())}


def coincidences(rows: list[dict[str, str]], case_strata: dict[str, str] | None = None
                 ) -> list[dict[str, str]]:
    """Every development case whose FrameBench id, read as a **global** id, names some other
    incident — with that other incident's stratum when the strata table is given. This is the
    false-alarm surface: the rows whose ``looks_like_stratum`` is not ``development`` are the ones
    that read as a G3-freeze breach, and they are a numbering coincidence, nothing more."""
    out = []
    for r in rows:
        if r["framebench_case_id"] == r["g0_case_id"]:
            continue  # the one id that means the same incident in both namespaces
        row = {"framebench_case_id": r["framebench_case_id"], "real_g0_case_id": r["g0_case_id"]}
        if case_strata is not None:
            row["looks_like_stratum"] = case_strata.get(r["framebench_case_id"], "unknown")
        out.append(row)
    return out


def check_strata(rows: list[dict[str, str]], case_strata: dict[str, str]) -> list[str]:
    """The development cases whose **real** global id is not in the development stratum. Any
    non-empty result is a research-integrity failure, not a naming problem."""
    return sorted(r["g0_case_id"] for r in rows
                  if case_strata.get(r["g0_case_id"]) != DEV_STRATUM)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def same_case_proof(rows: list[dict[str, str]], fb_root: Path = FB_ROOT,
                    clean_root: Path = CLEAN_ROOT, member: str = "metrics.csv"
                    ) -> list[dict[str, object]]:
    """For each pair, sha256 of ``<fb_root>/<fb>/clean/<member>`` against
    ``<clean_root>/<g0>/<member>``: the crosswalk is right only if the two ids name the same bytes.
    Pairs whose files are absent are reported as ``present: False`` rather than skipped, so a
    half-populated tree cannot look like a clean run."""
    out = []
    for r in rows:
        a = Path(fb_root) / r["framebench_case_id"] / "clean" / member
        b = Path(clean_root) / r["g0_case_id"] / member
        present = a.exists() and b.exists()
        out.append({"framebench_case_id": r["framebench_case_id"], "g0_case_id": r["g0_case_id"],
                    "present": present,
                    "sha256": sha256(a) if present else None,
                    "identical": bool(present and sha256(a) == sha256(b))})
    return out


def write_csv(rows: list[dict[str, str]], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(COLUMNS))
        w.writeheader()
        w.writerows([{c: r[c] for c in COLUMNS} for r in rows])
    return path


def read_csv(path: Path = FIXTURE) -> list[dict[str, str]]:
    rows = [{c: _case_id(r[c], str(path)) if c.endswith("case_id") else _source(r[c], str(path))
             for c in COLUMNS} for r in csv.DictReader(Path(path).open())]
    return sorted(rows, key=lambda r: r["framebench_case_id"])


def report(*, answers_jsonl: Path = ANSWERS, sources_csv: Path = SOURCES,
           strata_csv: Path | None = None, fb_root: Path | None = None,
           clean_root: Path | None = None) -> dict[str, object]:
    rows = crosswalk(answers_jsonl, sources_csv)
    st = strata(strata_csv) if strata_csv else None
    out: dict[str, object] = {
        "cases": len(rows),
        "crosswalk": rows,
        "ids_meaning_the_same_incident_in_both_namespaces":
            [r["framebench_case_id"] for r in rows if r["framebench_case_id"] == r["g0_case_id"]],
        "coincident_ids": coincidences(rows, st),
    }
    if st is not None:
        out["strata_csv"] = str(strata_csv)
        out["development_cases_outside_the_development_stratum"] = check_strata(rows, st)
        out["coincident_ids_that_look_like_s1_test"] = sorted(
            c["framebench_case_id"] for c in out["coincident_ids"]  # type: ignore[union-attr]
            if c.get("looks_like_stratum") != DEV_STRATUM)
    if fb_root and clean_root:
        proof = same_case_proof(rows, fb_root, clean_root)
        out["same_case_proof"] = proof
        out["pairs_checked"] = sum(1 for p in proof if p["present"])
        out["pairs_identical"] = sum(1 for p in proof if p["identical"])
    ok = (out["cases"] == N_DEV_CASES
          and (st is None or not out["development_cases_outside_the_development_stratum"])
          and ("same_case_proof" not in out
               or out["pairs_identical"] == out["pairs_checked"] == len(rows)))
    out["result"] = "pass" if ok else "fail"
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--answers", type=Path, default=ANSWERS)
    p.add_argument("--sources", type=Path, default=SOURCES)
    p.add_argument("--strata", type=Path, help="G0's s1_seal_cases.csv, in the records repo")
    p.add_argument("--fb-root", type=Path, help=f"default {FB_ROOT} when --clean-root is given")
    p.add_argument("--clean-root", type=Path, help=f"default {CLEAN_ROOT} when --fb-root is given")
    p.add_argument("--json", type=Path, help="write the full report here")
    p.add_argument("--write-fixture", action="store_true", help=f"rewrite {FIXTURE}")
    p.add_argument("--fixture", type=Path, default=FIXTURE)
    a = p.parse_args(argv)

    fb_root = a.fb_root or (FB_ROOT if a.clean_root else None)
    clean_root = a.clean_root or (CLEAN_ROOT if a.fb_root else None)
    rep = report(answers_jsonl=a.answers, sources_csv=a.sources, strata_csv=a.strata,
                 fb_root=fb_root, clean_root=clean_root)
    if a.write_fixture:
        write_csv(rep["crosswalk"], a.fixture)  # type: ignore[arg-type]
        print(f"wrote {a.fixture}")
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n")
    print(json.dumps({k: v for k, v in rep.items()
                      if k not in ("crosswalk", "same_case_proof", "coincident_ids")}, indent=2,
                     sort_keys=True))
    return 0 if rep["result"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
