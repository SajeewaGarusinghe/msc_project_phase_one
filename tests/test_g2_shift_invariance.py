"""G2 review change 3 (replaces the AF1 offset sweep): shifting timestamps never changes a verdict.

The matcher pairs by span id and R1 reads durations only, so a constant offset on every timestamp,
or on one service's timestamps (an AF1-style clock offset), must leave every R1 and R2 reason and
detail identical. Enforced here, on synthetic pairs that include contradictions and on a slice of a
real development case when one is present.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from provrca_bench.provrca.chain import judge_spans
from provrca_bench.provrca.rules import Config

CFG = Config.load()
COLS = ["reason", "detail", "role", "tier", "route", "partner",
        "r1_reason", "r1_detail", "r2_reason", "r2_detail", "verdict"]
SHIFTS_US = [1, -1, 1_000, -5_000, 10_000, -10_000, 250_000, -250_000, 3_600_000_000, 10**12]
DEV_CASE = Path(__file__).resolve().parents[1] / "cases/framebench-dev/re2-ob-0001/clean/traces.csv"


def _span(sid, parent, svc, meth, op, start, dur, code="0"):
    return {"traceID": "t" + sid[0], "spanID": sid, "parentSpanID": parent, "serviceName": svc,
            "methodName": meth, "operationName": op, "startTime": str(start),
            "startTimeMillis": str(start // 1000), "duration": str(dur), "statusCode": code}


def synthetic() -> pd.DataFrame:
    FE, CUR, CO = "frontendservice", "currencyservice", "checkoutservice"
    op = "hipstershop.CurrencyService/Convert"
    rows = []
    # (client dur, server dur, client code, server code): compatible, R1 contradiction, equality,
    # R2 conflict, client-generated, deadline
    for i, (cd, sd, cc, sc) in enumerate([(1000, 100, "0", "0"), (100, 1000, "0", "0"),
                                          (500, 500, "0", "0"), (900, 100, "0", "13"),
                                          (900, 100, "14", "0"), (100, 900, "4", "0")]):
        t = 1_705_696_521_000_000 + i * 10_000
        rows += [_span(f"{i}r", "", FE, "", "GET /", t, 5000),
                 _span(f"{i}c", f"{i}r", FE, "Convert", op, t + 10, cd, cc),
                 _span(f"{i}s", f"{i}c", CUR, "Convert", "/" + op, t + 20, sd, sc)]
    # an unlisted route (checkout -> currency is ROOT_CLIENT-only; this one has a same-service caller)
    t = 1_705_696_600_000_000
    rows += [_span("9r", "", CO, "", "PlaceOrder", t, 5000),
             _span("9c", "9r", CO, "GetQuote", "hipstershop.ShippingService/GetQuote", t + 5, 10),
             _span("9s", "9c", "shippingservice", "GetQuote", "/hipstershop.ShippingService/GetQuote", t, 900)]
    return pd.DataFrame(rows)


def shift(df: pd.DataFrame, d: int, service: str | None = None) -> pd.DataFrame:
    out = df.copy()
    m = out.serviceName == service if service else pd.Series(True, index=out.index)
    st = pd.to_numeric(out.startTime[m]) + d
    out.loc[m, "startTime"] = st.astype("int64").astype(str)
    out.loc[m, "startTimeMillis"] = (st // 1000).astype("int64").astype(str)
    return out


def verdicts(df: pd.DataFrame) -> pd.DataFrame:
    return judge_spans(df, CFG, attribution=False)[COLS]


def test_synthetic_fixture_is_not_trivial():
    v = verdicts(synthetic())
    assert (v.r1_reason == "R1_ENCLOSURE_FAIL").sum() == 1
    assert (v.r2_reason == "R2_STATUS_CONFLICT").sum() == 1
    assert (v.r1_reason == "OK_ENCLOSED").sum() >= 2


@pytest.mark.parametrize("d", SHIFTS_US)
def test_constant_shift_of_all_timestamps_changes_no_verdict(d):
    base = synthetic()
    pd.testing.assert_frame_equal(verdicts(base), verdicts(shift(base, d)))


@pytest.mark.parametrize("svc", ["frontendservice", "currencyservice", "shippingservice"])
@pytest.mark.parametrize("d", [-250_000, -10_000, 10_000, 250_000])
def test_one_service_clock_offset_changes_no_verdict(svc, d):
    base = synthetic()
    pd.testing.assert_frame_equal(verdicts(base), verdicts(shift(base, d, svc)))


@pytest.mark.skipif(not DEV_CASE.exists(), reason="no development case on this machine")
@pytest.mark.parametrize("d", [-250_000, 1, 10**12])
def test_constant_shift_on_a_real_dev_slice(d):
    base = pd.read_csv(DEV_CASE, dtype=str, keep_default_na=False, nrows=60_000)
    v0 = verdicts(base)
    assert (v0.r1_reason == "OK_ENCLOSED").sum() > 1000
    pd.testing.assert_frame_equal(v0, verdicts(shift(base, d)))
    pd.testing.assert_frame_equal(v0, verdicts(shift(base, d, "productcatalogservice")))
