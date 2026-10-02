from dataclasses import replace
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.accounting_audit import AuditSettings, run_ledger


def inputs():
    dates = pd.bdate_range("2024-01-04", periods=5)
    base = pd.DataFrame({"spot": 100., "etf_adj_close": [100, 100, 101, 102, 102], "div_yield": 0.}, index=dates)
    panel = pd.DataFrame([{"trade_date": day, "contract": "A", "fut_close": price, "dte": 40 - i}
                          for i, (day, price) in enumerate(zip(dates, [104, 104, 103, 102, 101]))])
    return base, panel


def test_next_close_fixed_units_and_dividends_once():
    base, panel = inputs()
    settings = replace(AuditSettings(), etf_fee=0, futures_fee=0, combined_slippage=0, funding_rate=0, borrow_rate=0)
    result = run_ledger(base, panel, settings)
    assert result.event.tolist() == ["flat", "entry", "hold", "hold", "terminal_exit"]
    assert result.gross_pnl.sum() == pytest.approx(.02 + 3 / 104)
    np.testing.assert_allclose(result.equity, 1.12 + result.net_pnl.cumsum())
    # A newly near-dated contract must never splice its price into the held leg.
    extra = panel.iloc[2:].copy(); extra["contract"] = "B"; extra["fut_close"] = 999; extra["dte"] = 25
    np.testing.assert_allclose(run_ledger(base, pd.concat([panel, extra]), settings).net_pnl, result.net_pnl)


def test_calendar_funding_and_missing_held_price():
    base, panel = inputs()
    result = run_ledger(base, panel)
    assert result.loc[2, "funding_cost"] == pytest.approx(.06 * 3 / 365)  # Friday to Monday
    assert result.execution_cost.sum() > 0
    with pytest.raises(ValueError, match="Missing held-contract"):
        run_ledger(base, panel.drop(index=2))


def test_expiry_exit_scheduled_before_holiday_gap():
    dates = pd.to_datetime(["2026-06-15", "2026-06-16", "2026-06-17", "2026-06-18", "2026-06-22", "2026-06-23"])
    base = pd.DataFrame({"spot": 100., "etf_adj_close": 100., "div_yield": 0.}, index=dates)
    panel = pd.DataFrame({"trade_date": dates[:-1], "contract": "A", "fut_close": 104.,
                          "dte": (pd.Timestamp("2026-06-22") - dates[:-1]).days})
    result = run_ledger(base, panel, replace(AuditSettings(), min_entry_dte=5))
    assert result.event.tolist() == ["flat", "entry", "hold", "hold", "exit", "flat"]
    assert result.loc[4, "funding_cost"] == pytest.approx(.06 * 4 / 365)
    assert result.loc[4, "side_after_close"] == 0
