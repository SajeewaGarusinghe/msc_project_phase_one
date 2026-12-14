"""K53: the `re2-ob-NNNN` id namespaces, and the crosswalk between them.

FrameBench numbers a set contiguously from 1; G0's ids are global. The same string therefore names
different incidents in `cases/framebench-dev` and `cases/clean`, and 21 of the development set's ids
look like S1 (test) cases when read as global ids. These tests pin the crosswalk, the count, and the
fact that the collision is in the *numbering* only — every development case's real global id is in
the development stratum.

The data trees (`cases/`, `sealed/`, `parity/`) are gitignored, so the tests that need them skip
when they are absent, in the manner of `tests/test_framebench.py`. The ones that matter most — that
the committed fixture is a bijection, and that it is what the join produces — run everywhere.
"""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pytest

from provrca_bench.framebench import case_ids as ci

REPO = Path(__file__).resolve().parents[1]
# G0's strata table lives in the records repo, which is a sibling checkout, not a dependency.
RECORDS = Path(os.environ.get("MSC_PROJECT_ROOT", Path.home() / "Msc-project"))
STRATA = RECORDS / "09-results/g0/s1-seal/2026-11-14/s1_seal_cases.csv"

# The 21 development ids whose string is an S1 (test) case in the global namespace. Named here so
# the number is pinned by the record rather than rediscovered by the next reader; the 8 Dec review
# said 11 and was not checked.
LOOK_LIKE_S1 = {"re2-ob-0002", "re2-ob-0003", "re2-ob-0005", "re2-ob-0006", "re2-ob-0007",
                "re2-ob-0010", "re2-ob-0012", "re2-ob-0015", "re2-ob-0016", "re2-ob-0018",
                "re2-ob-0019", "re2-ob-0022", "re2-ob-0024", "re2-ob-0025", "re2-ob-0026",
                "re2-ob-0027", "re2-ob-0028", "re2-ob-0031", "re2-ob-0032", "re2-ob-0034",
                "re2-ob-0035"}


def _fixture_rows():
    return ci.read_csv(ci.FIXTURE)


def test_fixture_is_a_bijection_over_36_cases():
    rows = _fixture_rows()
    assert len(rows) == ci.N_DEV_CASES == 36
    assert len({r["framebench_case_id"] for r in rows}) == 36
    assert len({r["g0_case_id"] for r in rows}) == 36
    assert len({r["source"] for r in rows}) == 36


def test_fixture_agrees_with_the_tracked_g0_sources():
    """The fixture must be derivable from the other tracked table; it is not a free-standing list."""
    g0 = ci.g0_sources(ci.SOURCES)
    for r in _fixture_rows():
        assert g0[r["source"]] == r["g0_case_id"], r


def test_only_case_0001_means_the_same_incident_in_both_namespaces():
    rows = _fixture_rows()
    same = [r["framebench_case_id"] for r in rows if r["framebench_case_id"] == r["g0_case_id"]]
    assert same == ["re2-ob-0001"]
    assert len(ci.coincidences(rows)) == 35


def test_twenty_one_ids_look_like_s1_test_cases_and_none_is_one():
    if not STRATA.exists():
        pytest.skip(f"records repo not present: {STRATA}")
    rows, st = _fixture_rows(), ci.strata(STRATA)
    looks = {c["framebench_case_id"] for c in ci.coincidences(rows, st)
             if c["looks_like_stratum"] != ci.DEV_STRATUM}
    assert looks == LOOK_LIKE_S1
    assert len(looks) == 21
    # and the substantive claim: no development case *is* a test case
    assert ci.check_strata(rows, st) == []
    assert {st[r["g0_case_id"]] for r in rows} == {ci.DEV_STRATUM}


def test_crosswalk_rederives_the_fixture():
    if not ci.ANSWERS.exists():
        pytest.skip(f"gitignored export not present: {ci.ANSWERS}")
    assert ci.crosswalk(ci.ANSWERS, ci.SOURCES) == _fixture_rows()


def test_the_two_ids_name_the_same_bytes():
    """The generalisation of K53's single-pair hash proof to all 36 pairs."""
    if not (ci.FB_ROOT.exists() and ci.CLEAN_ROOT.exists()):
        pytest.skip("gitignored case trees not present")
    proof = ci.same_case_proof(_fixture_rows())
    assert len(proof) == 36
    assert all(p["present"] for p in proof), [p for p in proof if not p["present"]][:3]
    assert all(p["identical"] for p in proof), [p for p in proof if not p["identical"]][:3]


def test_the_recorded_pair_still_holds():
    """The hash the 8 Dec record published, by the ids it published them under."""
    a = ci.FB_ROOT / "re2-ob-0002" / "F1-T2-high-20261125" / "metrics.csv"
    b = ci.CLEAN_ROOT / "re2-ob-0004" / "metrics.csv"
    if not (a.exists() and b.exists()):
        pytest.skip("gitignored case trees not present")
    want = "ca4be761207241c8c8d2111ebec6bab6cb5af45a71af4fbe8fa59af00aa84619"
    assert ci.sha256(a) == ci.sha256(b) == want


# --- negative controls: the checks must refuse, not shrug -------------------------------------

def _answers(tmp_path: Path, pairs) -> Path:
    p = tmp_path / "answers.jsonl"
    p.write_text("".join(json.dumps({"case_id": c, "source": s}) + "\n" for c, s in pairs))
    return p


def _sources(tmp_path: Path, pairs) -> Path:
    p = tmp_path / "sources.csv"
    with p.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["g0_case_id", "source"])
        w.writerows([[g, s] for s, g in pairs])
    return p


def test_an_unmatched_source_is_an_error_not_a_short_crosswalk(tmp_path):
    a = _answers(tmp_path, [("re2-ob-0001", "a/1"), ("re2-ob-0002", "b/1")])
    s = _sources(tmp_path, [("a/1", "re2-ob-0005")])
    with pytest.raises(SystemExit, match="no global case id for 1 source"):
        ci.crosswalk(a, s, n=2)


def test_two_cases_mapping_to_one_global_id_is_an_error(tmp_path):
    a = _answers(tmp_path, [("re2-ob-0001", "a/1"), ("re2-ob-0002", "b/1")])
    s = _sources(tmp_path, [("a/1", "re2-ob-0005"), ("b/1", "re2-ob-0005")])
    with pytest.raises(SystemExit, match="distinct global case ids"):
        ci.crosswalk(a, s, n=2)


def test_a_wrong_case_count_is_an_error(tmp_path):
    a = _answers(tmp_path, [("re2-ob-0001", "a/1")])
    s = _sources(tmp_path, [("a/1", "re2-ob-0005")])
    with pytest.raises(SystemExit, match="expected 36 cases, got 1"):
        ci.crosswalk(a, s)
    assert ci.crosswalk(a, s, n=None) == [
        {"framebench_case_id": "re2-ob-0001", "source": "a/1", "g0_case_id": "re2-ob-0005"}]


def test_a_malformed_id_or_source_is_refused(tmp_path):
    bad_id = _answers(tmp_path, [("re2ob1", "a/1")])
    with pytest.raises(SystemExit, match="not an re2-ob-NNNN case id"):
        ci.framebench_sources(bad_id)
    bad_src = _answers(tmp_path, [("re2-ob-0001", "a")])
    with pytest.raises(SystemExit, match="not a <template>/<rep> incident source"):
        ci.framebench_sources(bad_src)


def test_a_doctored_crosswalk_row_fails_the_byte_proof():
    """One row pointed at the wrong global id must be caught by the hashes, not accepted."""
    if not (ci.FB_ROOT.exists() and ci.CLEAN_ROOT.exists()):
        pytest.skip("gitignored case trees not present")
    rows = _fixture_rows()
    doctored = [dict(r) for r in rows]
    doctored[1]["g0_case_id"] = rows[2]["g0_case_id"]
    proof = ci.same_case_proof(doctored)
    assert sum(1 for p in proof if p["identical"]) == 35
    assert not proof[1]["identical"]


def test_a_case_whose_real_global_id_is_a_test_case_is_reported():
    """If a development set ever did draw an S1 case, check_strata must name it."""
    rows = [{"framebench_case_id": "re2-ob-0001", "source": "a/1", "g0_case_id": "re2-ob-0002"}]
    assert ci.check_strata(rows, {"re2-ob-0002": "S1 (test)"}) == ["re2-ob-0002"]
    assert ci.check_strata(rows, {"re2-ob-0002": "development"}) == []


def test_report_fails_when_a_pair_is_missing(tmp_path):
    a = _answers(tmp_path, [("re2-ob-0001", "a/1")])
    s = _sources(tmp_path, [("a/1", "re2-ob-0005")])
    rows = ci.crosswalk(a, s, n=None)
    proof = ci.same_case_proof(rows, tmp_path / "fb", tmp_path / "clean")
    assert proof == [{"framebench_case_id": "re2-ob-0001", "g0_case_id": "re2-ob-0005",
                      "present": False, "sha256": None, "identical": False}]
