"""Wild cluster bootstrap-t, Holm, gatekeeping and TOST (plan section 3; senior review changes 1,
3, 4, 7, 12). Pure numpy.

**The estimator.** Every estimand is a linear combination of *component means*
``theta = sum_j c_j m_j``. A component is a sub-cluster mean (a root-cause service within a
stratum, or a template, or a case for the case-level sensitivity). Components are grouped into
*sides*: one side for a weighted mean (H1, H3, every DiD), two sides for a contrast of group means
(H1b: clean-wrong minus clean-right). Within a side the ``|c_j|`` sum to 1 and carry the side's
sign ``sigma``. Components are grouped into bootstrap *units* g (clusters), and every unit gets
**one** Webb draw. A unit may hold several components: the merged ``emailservice`` cluster across
S1 and S3 is one unit with two components, so its score is the single term
``w1 (m1 - mu) + w3 (m3 - mu)``, squared once, with G counting it once in ``G / (G - 1)``
(review change 4). Squaring the two pieces separately would make the merge do nothing.

**Score and standard error.** ``s_g(mu) = sum_{j in g} c_j (m_j - mu_side(j))`` and
``se^2 = G/(G-1) * sum_g s_g(mu_hat)^2``. Residuals are centred on the pooled side mean (review
section 2: conservative when strata differ; stated).

**WCR (null imposed; review change 1).** Under ``H0: theta = theta0`` the side means are restricted
by an equal shift, ``mu_tilde = mu_hat - sigma * (theta_hat - theta0) / n_sides`` (for one side,
``mu_tilde = theta0``). Bootstrap means are ``m*_j = mu_tilde + v_g u_j`` with
``u_j = m_j - mu_tilde``; the bootstrap t is ``(theta* - theta0) / se*`` with ``se*`` from the
bootstrap sample's own unrestricted fit. Both ``theta* - theta0`` and the bootstrap scores are
linear in the draws, so a whole draw matrix is evaluated with two matrix products.

**Draws.** Webb's six-point weights. All ``6^G`` draws are enumerated when ``G <= 7`` (exact, no
seed). Otherwise ``B`` draws come from ``numpy.random.Generator(PCG64(seed))`` with
``seed = int(sha256(estimand_name + master_seed))`` (never Python's ``hash()``), so adding a table
cannot shift another table's draws.

**p-values** are one-sided, ``(1 + #{t* >= t}) / (B + 1)`` (``<=`` for ``alternative="less"``).
Under enumeration ``B = 6^G`` and the identity draw is among the draws, so the formula is
conservative by at most ``1 / (B + 1)``; it is kept uniform rather than special-cased.

**Intervals** invert the WCR test by bisection over theta0 with the same draws: the two-sided
level-L interval is the set of theta0 not rejected by either one-sided test at ``(1 - L) / 2``.
An interval end that is never reached within the search range is reported as +-inf (this is what
happens at G = 2, where the smallest attainable p-value exceeds 0.025).

**Zero variance (review change 7).** If ``se = 0`` the observed t is ``+inf``, ``-inf`` or ``0``
by the sign of ``theta_hat - theta0``; a bootstrap draw with ``se* = 0`` likewise gets
``+-inf`` or ``0``. When every cluster agrees exactly, the inverted interval therefore collapses to
the point estimate; the result is flagged ``zero_variance``.

**WCU percentile-t** (unrestricted residuals ``m_j - mu_hat``) is computed as a reported
sensitivity only.
"""
from __future__ import annotations

import hashlib
import itertools
import math
from dataclasses import dataclass, field

import numpy as np

WEBB = np.array([-math.sqrt(1.5), -1.0, -math.sqrt(0.5), math.sqrt(0.5), 1.0, math.sqrt(1.5)])
EPS = 1e-12


# ------------------------------------------------------------------ the design
@dataclass
class Design:
    """Component means, coefficients, sides and units of one estimand (module docstring)."""
    m: np.ndarray
    c: np.ndarray
    side: np.ndarray
    unit: np.ndarray
    sigma: np.ndarray
    unit_names: list = field(default_factory=list)
    component_names: list = field(default_factory=list)

    def __post_init__(self):
        self.m = np.asarray(self.m, float)
        self.c = np.asarray(self.c, float)
        self.side = np.asarray(self.side, int)
        self.unit = np.asarray(self.unit, int)
        self.sigma = np.asarray(self.sigma, float)
        for s in range(len(self.sigma)):
            tot = np.abs(self.c[self.side == s]).sum()
            if not math.isclose(tot, 1.0, rel_tol=0, abs_tol=1e-9):
                raise ValueError(f"side {s}: |c| sums to {tot}, not 1")
            if np.any(np.sign(self.c[self.side == s]) * self.sigma[s] < 0):
                raise ValueError(f"side {s}: coefficient signs disagree with sigma")

    @property
    def G(self) -> int:
        return int(self.unit.max()) + 1 if len(self.unit) else 0

    @property
    def theta(self) -> float:
        return float(self.c @ self.m)

    def side_means(self) -> np.ndarray:
        return np.array([np.abs(self.c[self.side == s]) @ self.m[self.side == s]
                         for s in range(len(self.sigma))])

    def restricted_means(self, theta0: float) -> np.ndarray:
        n = len(self.sigma)
        return self.side_means() - self.sigma * (self.theta - theta0) / n

    def scores(self, mu_side: np.ndarray) -> np.ndarray:
        r = self.c * (self.m - mu_side[self.side])
        return np.bincount(self.unit, weights=r, minlength=self.G)

    def se(self) -> float:
        g = self.G
        if g < 2:
            return float("nan")
        s = self.scores(self.side_means())
        return float(math.sqrt(max(0.0, (s ** 2).sum() * g / (g - 1))))

    def A(self, u: np.ndarray) -> np.ndarray:
        """G x G matrix with bootstrap scores ``S* = V @ A`` for residuals ``u``."""
        G, S = self.G, len(self.sigma)
        P = np.zeros((len(self.m), G))
        P[np.arange(len(self.m)), self.unit] = 1.0
        Q = np.zeros((len(self.m), S))
        Q[np.arange(len(self.m)), self.side] = 1.0
        s = P.T @ (self.c * u)                      # s_g
        R = (Q * (np.abs(self.c) * u)[:, None]).T @ P   # S x G
        T = P.T @ (Q * self.c[:, None])                  # G x S
        return np.diag(s) - R.T @ T.T


def _safe_t(num: np.ndarray, se: np.ndarray) -> np.ndarray:
    num, se = np.asarray(num, float), np.asarray(se, float)
    out = np.zeros(np.broadcast(num, se).shape)
    pos = se > EPS
    np.divide(num, se, out=out, where=pos)
    zero = ~pos
    out = np.where(zero & (num > EPS), np.inf, out)
    out = np.where(zero & (num < -EPS), -np.inf, out)
    return out


# ------------------------------------------------------------------ draws
_ENUM_CACHE: dict[int, np.ndarray] = {}


def seed_for(name: str, master_seed: str) -> int:
    return int(hashlib.sha256((name + str(master_seed)).encode()).hexdigest(), 16)


def draws(G: int, name: str, *, master_seed: str, B: int = 10000, enumerate_max_G: int = 7) -> np.ndarray:
    """Webb draws: all 6^G when G <= enumerate_max_G, else B from PCG64 keyed by name."""
    if G <= enumerate_max_G:
        if G not in _ENUM_CACHE:
            _ENUM_CACHE[G] = np.array(list(itertools.product(WEBB, repeat=G)), float).reshape(-1, G)
        return _ENUM_CACHE[G]
    rng = np.random.Generator(np.random.PCG64(seed_for(name, master_seed)))
    return WEBB[rng.integers(0, 6, size=(B, G))]


# ------------------------------------------------------------------ the tests
def t_observed(d: Design, theta0: float) -> float:
    return float(_safe_t(d.theta - theta0, d.se()))


def t_boot_wcr(d: Design, theta0: float, V: np.ndarray) -> np.ndarray:
    G = d.G
    mu_t = d.restricted_means(theta0)
    u = d.m - mu_t[d.side]
    s = d.scores(mu_t)
    num = V @ s
    Sstar = V @ d.A(u)
    se = np.sqrt(np.maximum(0.0, (Sstar ** 2).sum(1) * G / (G - 1)))
    return _safe_t(num, se)


def p_value(d: Design, theta0: float, alternative: str, V: np.ndarray) -> float:
    t = t_observed(d, theta0)
    tb = t_boot_wcr(d, theta0, V)
    tol = 1e-10 * max(1.0, abs(t)) if np.isfinite(t) else 0.0
    if alternative == "greater":
        k = int((tb >= t - tol).sum())
    elif alternative == "less":
        k = int((tb <= t + tol).sum())
    else:
        raise ValueError(alternative)
    return (1 + k) / (len(V) + 1)


def invert(d: Design, V: np.ndarray, level: float, tol: float = 1e-6,
           limit: float = 1e3) -> tuple[float, float]:
    """Two-sided ``level`` interval by inverting the WCR test (module docstring)."""
    a2 = (1.0 - level) / 2.0
    th = d.theta
    se = d.se()
    step = max(se if np.isfinite(se) else 0.0, 1e-3)

    def bound(direction: int) -> float:
        alt = "greater" if direction < 0 else "less"
        rejected = lambda x: p_value(d, x, alt, V) <= a2
        near, far = th, None
        k = 0
        while True:
            x = th + direction * step * (2 ** k)
            if abs(x - th) > limit * max(1.0, abs(th)):
                return direction * math.inf
            if rejected(x):
                far = x
                break
            near = x
            k += 1
        while abs(far - near) > tol:
            mid = 0.5 * (far + near)
            if rejected(mid):
                far = mid
            else:
                near = mid
        return 0.5 * (far + near)

    lo, hi = bound(-1), bound(+1)
    if se <= EPS:
        lo = th if abs(lo - th) <= 2 * tol else lo
        hi = th if abs(hi - th) <= 2 * tol else hi
    return lo, hi


def wcu(d: Design, V: np.ndarray, level: float) -> tuple[float, float]:
    """WCU percentile-t interval (sensitivity)."""
    G = d.G
    mu = d.side_means()
    u = d.m - mu[d.side]
    se = d.se()
    Sstar = V @ d.A(u)
    num = V @ d.scores(mu)
    ses = np.sqrt(np.maximum(0.0, (Sstar ** 2).sum(1) * G / (G - 1)))
    tb = _safe_t(num, ses)
    tb = tb[np.isfinite(tb)]
    if not len(tb) or not np.isfinite(se):
        return (float("nan"), float("nan"))
    a2 = (1 - level) / 2
    qlo, qhi = np.quantile(tb, [a2, 1 - a2])
    return (d.theta - qhi * se, d.theta - qlo * se)


@dataclass
class Result:
    estimate: float
    se: float
    G: int
    B: int
    enumerated: bool
    ci95: tuple
    ci90: tuple | None = None
    p: float | None = None
    alternative: str | None = None
    theta0: float | None = None
    zero_variance: bool = False
    wcu95: tuple | None = None
    note: str = ""


def analyse(d: Design, name: str, cfg: dict, *, alternative: str | None = None,
            theta0: float = 0.0, want_p: bool = False, want_ci90: bool = False,
            want_wcu: bool = False) -> Result:
    """Point estimate, WCR p (only when ``want_p``), inverted 95% (and 90%) intervals."""
    bc = cfg["bootstrap"]
    G = d.G
    if G < 2:
        return Result(d.theta if len(d.m) else float("nan"), float("nan"), G, 0, False,
                      (float("nan"), float("nan")), note=f"G = {G}: no inference")
    V = draws(G, name, master_seed=cfg["master_seed"], B=bc["B"], enumerate_max_G=bc["enumerate_max_G"])
    se = d.se()
    r = Result(estimate=d.theta, se=se, G=G, B=len(V), enumerated=G <= bc["enumerate_max_G"],
               ci95=invert(d, V, cfg["alpha"]["two_sided_interval"], tol=bc["bisection_tol"]),
               zero_variance=se <= EPS)
    if want_ci90:
        r.ci90 = invert(d, V, cfg["alpha"]["tost_interval"], tol=bc["bisection_tol"])
    if want_p:
        r.p, r.alternative, r.theta0 = p_value(d, theta0, alternative, V), alternative, theta0
    if want_wcu:
        r.wcu95 = wcu(d, V, cfg["alpha"]["two_sided_interval"])
    notes = []
    if G < bc["min_clusters_for_inference"]:
        notes.append(f"degenerate: G = {G} < {bc['min_clusters_for_inference']}; inference not "
                     "interpretable")
    if r.zero_variance:
        notes.append("zero variance: every cluster agrees; interval collapses to the estimate")
    r.note = "; ".join(notes)
    return r


# ------------------------------------------------------------------ decisions
def holm(pvals: dict[str, float], alpha: float) -> dict[str, dict]:
    """Holm's step-down: adjusted p-values and reject flags, keyed as given."""
    keys = sorted(pvals, key=lambda k: (pvals[k], k))
    m = len(keys)
    out, running, stop = {}, 0.0, False
    for i, k in enumerate(keys):
        adj = min(1.0, max(running, (m - i) * pvals[k]))
        running = adj
        thresh = alpha / (m - i)
        rej = (not stop) and pvals[k] <= thresh
        if not rej:
            stop = True
        out[k] = {"p": pvals[k], "p_holm": adj, "threshold": thresh, "reject": rej}
    return out


def tost(ci90: tuple, margin: float) -> bool:
    """Equivalence: the 90% interval lies inside (-margin, +margin)."""
    lo, hi = ci90
    return bool(lo > -margin and hi < margin)


def gatekeep_h3(ni_ci95: tuple, margin: float, sup_ci95: tuple | None) -> dict:
    """Fixed sequence: noninferiority first, superiority only if NI passes."""
    ni = bool(ni_ci95[0] > -margin)
    out = {"ni_pass": ni, "ni_wording": "noninferior" if ni else "noninferiority not shown"}
    if not ni:
        out.update(sup_status="not tested", sup_pass=None)
    else:
        sp = bool(sup_ci95 is not None and sup_ci95[0] > 0)
        out.update(sup_status="superior" if sp else "superiority not shown", sup_pass=sp)
    return out


# ------------------------------------------------------------------ RQ3: pairs cluster bootstrap
def pairs_bootstrap_ratio(num: np.ndarray, den: np.ndarray, strata: np.ndarray, name: str,
                          cfg: dict, level: float = 0.95) -> tuple[float, float, float]:
    """Pooled ratio sum(num)/sum(den) over clusters, with a percentile interval from resampling
    clusters with replacement within stratum (descriptive)."""
    num, den = np.asarray(num, float), np.asarray(den, float)
    tot = den.sum()
    est = num.sum() / tot if tot > 0 else float("nan")
    if len(num) < 2 or tot <= 0:
        return est, float("nan"), float("nan")
    rng = np.random.Generator(np.random.PCG64(seed_for(name, cfg["master_seed"])))
    B = cfg["bootstrap"]["B"]
    idx_by = [np.flatnonzero(strata == s) for s in sorted(set(strata))]
    picks = np.concatenate([ix[rng.integers(0, len(ix), size=(B, len(ix)))] for ix in idx_by], axis=1)
    n, d = num[picks].sum(1), den[picks].sum(1)
    ok = d > 0
    r = n[ok] / d[ok]
    a2 = (1 - level) / 2
    lo, hi = np.quantile(r, [a2, 1 - a2]) if len(r) else (float("nan"), float("nan"))
    return est, float(lo), float(hi)
