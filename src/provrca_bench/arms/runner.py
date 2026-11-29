"""The runner (build guide P4 step 1). Runs as the operator; the only party that knows which
variant a run is on. It lays out task views, plans a ledger row before each run, launches the arm
through ``boundary.launch_arm`` and copies the run's outputs back, then deletes the run directory.

**What the arm can learn (A4; senior review 28 Nov, changes 1-3, 8):**
- the run id is a random UUID, so it is not a hash of the variant that the arm could enumerate;
- the input is ``/srv/provrca/cases/<case>/<hmac(variant)>``, whose name is keyed by the sealed key;
- the run directory ``/srv/provrca/runs/<uuid>`` is 0700 and owned by the arm, and it is deleted
  after copy-back, so a later run (same uid) cannot read an earlier one's verdicts or trajectories;
- the API key is in a file readable only by the arm user, and is never put in an argv;
- the ledger (whose ``cell`` names family and dose) and the run map stay under the operator's home.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from provrca_bench.boundary import (ARM_USER, SEALER_USER, KEY_FILE, SealedStore, _sudo,
                                    launch_arm, variant_dirname)
from provrca_bench.contracts import LedgerRow
from provrca_bench.ledger import Ledger
from provrca_bench.taskview import make_task_view

SRV = Path(os.environ.get("PROVRCA_SRV", "/srv/provrca"))
ARM_OPT = Path(os.environ.get("PROVRCA_ARM_OPT", "/opt/provrca-arm"))
ARM_TIMEOUT_S = 1800          # one generous timeout for every arm (change 7)
KEEP = ("preds.jsonl", "preds.jsonl.trajectories", "usage.json", "audit", "probe.json", "stderr.log",
        "tool_outputs.jsonl.gz")


@dataclass(frozen=True)
class Job:
    case_id: str
    variant: str          # e.g. "clean" or "F2-T1-high-20261125": operator-side only
    arm: str
    mode: str = "M2"
    cell: str = "P4-T4"
    seed: int = 0


class Runner:
    def __init__(self, results: Path, *, gen: Path, tasks: Path, model: str,
                 cap_usd: float = 5.0, max_cost_usd: float = 0.10, srv: Path = SRV,
                 arm_opt: Path = ARM_OPT) -> None:
        self.results, self.gen, self.tasks = Path(results), Path(gen), Path(tasks)
        self.model, self.cap_usd, self.max_cost_usd = model, cap_usd, max_cost_usd
        self.srv, self.opt = Path(srv), Path(arm_opt)
        self.results.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.results / "ledger.csv")
        self.store = SealedStore(self.srv / "sealed")
        self.key = self._key()

    # -------------------------------------------------------------- the sealed key
    def _key(self) -> bytes:
        if not _sudo("test", "-e", str(self.store.path), check=False).returncode == 0:
            return self.store.create()
        r = subprocess.run(["sudo", "-n", "-u", SEALER_USER, "--", "cat",
                            str(self.store.path / KEY_FILE)], capture_output=True, check=True,
                           env={"PATH": "/usr/bin:/bin"})
        return r.stdout

    # -------------------------------------------------------------- layout
    def lay_out(self, case_id: str, variant: str) -> Path:
        """The variant's task view at ``cases/<case>/<hmac(variant)>`` (hard links, modes per A4)."""
        root = self.srv / "cases"
        case_dir = root / case_id
        vdir = case_dir / variant_dirname(variant, self.key)
        if not (vdir / "task.json").exists():
            case_dir.mkdir(parents=True, exist_ok=True)
            make_task_view(self.gen / case_id / variant, self.tasks / case_id / "task.json", vdir)
            for f in vdir.iterdir():
                os.chmod(f, 0o644)
            os.chmod(vdir, 0o755)
        os.chmod(case_dir, 0o711)
        os.chmod(root, 0o711)
        return vdir

    # -------------------------------------------------------------- one run
    def argv(self, job: Job, vdir: Path, run: Path, run_id: str, probe: Path | None = None) -> list[str]:
        a = [str(self.opt / "venv" / "bin" / "python"), "-m", "provrca_bench.arms.run_arm",
             "--arm", job.arm, "--mode", job.mode, "--input", str(vdir), "--run", str(run),
             "--run-id", run_id, "--model", self.model, "--max-cost-usd", str(self.max_cost_usd)]
        if job.arm in ("D1", "D4"):
            a += ["--config", str(self.opt / "config" / "track-a.json")]
        elif job.arm == "D2":                     # D2's frozen parameters (spec draft 3, section 3)
            a += ["--config", str(self.opt / "config" / "d2.json")]
        if probe is not None:
            a += ["--probe", str(probe)]
        else:
            a += ["--key-file", str(self.srv / "secrets" / "gemini.key")]
        return a

    def run(self, job: Job, *, probe_spec: dict | None = None) -> dict:
        self.ledger.check_cap(self.cap_usd)
        run_id = uuid.uuid4().hex
        vdir = self.lay_out(job.case_id, job.variant)
        self._map(run_id, job)
        if probe_spec is None:
            self.ledger.plan(LedgerRow(run_id=run_id, cell=f"{job.cell}/{job.arm}/{job.mode}/{job.variant}",
                                       case_id=job.case_id, arm=job.arm, seed=job.seed,
                                       model=self.model, status="running"))
        run = self.srv / "runs" / run_id
        _sudo("mkdir", "-m", "0700", str(run), user=ARM_USER)
        probe = None
        if probe_spec is not None:
            probe = run / "probe-spec.json"
            subprocess.run(["sudo", "-n", "-u", ARM_USER, "--", "sh", "-c", 'cat > "$0"', str(probe)],
                           input=json.dumps(probe_spec).encode(), check=True, env={"PATH": "/usr/bin:/bin"})
        try:
            p = launch_arm(self.argv(job, vdir, run, run_id, probe), cwd=self.srv / "runs",
                           home=run, timeout=ARM_TIMEOUT_S)
            rc, err = p.returncode, p.stderr
        except subprocess.TimeoutExpired as e:
            rc, err = -9, f"timeout after {ARM_TIMEOUT_S} s: {e}"
        out = self._collect(run, run_id, err)
        if probe_spec is None:
            usage = json.loads((out / "usage.json").read_text()) if (out / "usage.json").exists() else {}
            cost = usage.get("agent_cost_usd")
            ok = rc == 0 and cost is not None
            self.ledger.update(run_id, status="done" if ok else "failed",
                               tokens_in=int(usage.get("agent_tokens_in") or 0),
                               tokens_out=int(usage.get("agent_tokens_out") or 0),
                               cost_usd=float(cost or 0.0))
        return {"run_id": run_id, "rc": rc, "out": out}

    def _collect(self, run: Path, run_id: str, stderr: str) -> Path:
        """Copy the run's outputs to the operator's results tree, then delete the run directory."""
        out = self.results / "runs" / run_id
        out.mkdir(parents=True, exist_ok=True)
        (out / "stderr.log").write_text(stderr or "")
        for name in KEEP:
            if name == "stderr.log":
                continue
            src = run / name
            if _sudo("test", "-e", str(src), check=False).returncode == 0:
                _sudo("cp", "-a", str(src), str(out / name))
        _sudo("chown", "-R", f"{os.getuid()}:{os.getgid()}", str(out))
        _sudo("rm", "-rf", "--", str(run))
        return out

    def _map(self, run_id: str, job: Job) -> None:
        path = self.results / "run_map.csv"
        new = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["run_id", "case_id", "variant", "arm", "mode", "cell", "seed", "model"])
            w.writerow([run_id, job.case_id, job.variant, job.arm, job.mode, job.cell, job.seed, self.model])
