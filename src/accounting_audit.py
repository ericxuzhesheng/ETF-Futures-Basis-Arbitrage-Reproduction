"""Supplemental fixed-entry-quantity ledger; daily close execution is a proxy."""
from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class AuditSettings:
    allow_short: bool = False
    entry_rate: float = .03
    exit_rate: float = -.005
    min_entry_dte: int = 25
    exit_dte: int = 3
    etf_fee: float = .0005
    futures_fee: float = .00015
    combined_slippage: float = .0003
    funding_rate: float = .06
    borrow_rate: float = .06
    margin_rate: float = .12


def run_ledger(base, contracts, settings=AuditSettings()):
    """One unit entry notional per leg; hold quantities and contract until exit.

    Decisions use close t, executions use the SAME selected contract at close
    t+1. Dividends enter only through adjusted ETF prices. Funding/borrow are
    transparent calendar-day scenarios, not observed broker charges.
    """
    base = base.sort_index().copy()
    panel = contracts.sort_values(["trade_date", "dte", "contract"])
    if not isinstance(base.index, pd.DatetimeIndex) or base.index.has_duplicates:
        raise ValueError("Base requires a unique date index")
    if panel.duplicated(["trade_date", "contract"]).any():
        raise ValueError("Duplicate contract/date")
    if not np.isfinite(base[["spot", "etf_adj_close"]].to_numpy()).all() or (base[["spot", "etf_adj_close"]] <= 0).any().any():
        raise ValueError("Missing or invalid ETF/spot prices")
    by_contract = {c: frame.set_index("trade_date") for c, frame in panel.groupby("contract")}
    eligible = panel.loc[panel.dte >= settings.min_entry_dte]
    front = eligible.groupby("trade_date", sort=True).first()
    initial_capital = 1 + settings.margin_rate
    equity, state, held, pending = initial_capital, 0, None, None
    eqty, fqty, previous_etf, previous_future = 0., 0., 0., 0.
    rows = []
    previous_date = None
    for step, (day, observation) in enumerate(base.iterrows()):
        etf = float(observation.etf_adj_close)
        gross, fee, funding, borrow = 0., 0., 0., 0.
        event, ledger_contract = "flat", held
        calendar_days = (day - previous_date).days if previous_date is not None else 0
        if state:
            current = by_contract[held]
            if day not in current.index or not np.isfinite(current.at[day, "fut_close"]):
                raise ValueError(f"Missing held-contract price: {held} {day.date()}")
            future = float(current.at[day, "fut_close"])
            gross = state * (eqty * (etf - previous_etf) - fqty * (future - previous_future))
            funding = settings.funding_rate * calendar_days / 365  # one entry-notional unit
            borrow = settings.borrow_rate * eqty * previous_etf * calendar_days / 365 if state < 0 else 0.
            event = "hold"
            if pending == "exit" or day == base.index[-1]:
                fee = settings.etf_fee * eqty * etf + settings.futures_fee * fqty * future + settings.combined_slippage * (eqty * etf + fqty * future) / 2
                event = "terminal_exit" if day == base.index[-1] else "exit"
                state, held, pending = 0, None, None
            else:
                dte = float(current.at[day, "dte"])
                rate = (future / observation.spot - 1) * 365 / max(dte, 7) + observation.div_yield
                # The session calendar is known at decision time. Schedule the
                # next-close exit before a holiday gap crosses the expiry buffer.
                next_dte = dte - (base.index[step + 1] - day).days
                if next_dte <= settings.exit_dte or (state == 1 and rate <= settings.exit_rate) or (state == -1 and rate >= -settings.exit_rate):
                    pending = "exit"
            previous_etf, previous_future = etf, future
        elif isinstance(pending, tuple) and day != base.index[-1]:
            contract, side = pending
            pending = None
            current = by_contract[contract]
            if day not in current.index or not np.isfinite(current.at[day, "fut_close"]):
                raise ValueError(f"Missing execution price: {contract} {day.date()}")
            if current.at[day, "dte"] > settings.exit_dte:
                future = float(current.at[day, "fut_close"])
                state, held, ledger_contract = side, contract, contract
                eqty, fqty = 1 / etf, 1 / future
                previous_etf, previous_future = etf, future
                fee = settings.etf_fee + settings.futures_fee + settings.combined_slippage
                event = "entry"
        net = gross - fee - funding - borrow
        equity += net
        if equity <= 0:
            raise ValueError("Scenario exhausts the illustrative initial capital")
        required_margin = settings.margin_rate * fqty * previous_future if state else 0.
        rows.append({"date": day, "contract": ledger_contract, "event": event, "side_after_close": state,
                     "gross_pnl": gross, "execution_cost": fee, "funding_cost": funding, "borrow_cost": borrow,
                     "net_pnl": net, "equity": equity, "nav": equity / initial_capital,
                     "required_margin_scenario": required_margin})
        if not state and day != base.index[-1] and day in front.index and np.isfinite(observation.div_yield):
            candidate = front.loc[day]
            rate = (candidate.fut_close / observation.spot - 1) * 365 / max(candidate.dte, 7) + observation.div_yield
            if rate >= settings.entry_rate:
                pending = (candidate.contract, 1)
            elif settings.allow_short and rate <= -settings.entry_rate:
                pending = (candidate.contract, -1)
        previous_date = day
    return pd.DataFrame(rows)
