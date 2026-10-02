"""Fetch or replay a bounded, dated input snapshot and reconcile ledger scenarios."""
import argparse
from dataclasses import asdict, replace
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config import PAIRS
from src import data_tushare as data
from src.accounting_audit import AuditSettings, run_ledger


def fetch_inputs(pair, start, end, directory, basic):
    base_path, panel_path = directory / f"{pair.fut_code}_base.parquet", directory / f"{pair.fut_code}_contracts.parquet"
    if base_path.exists() and panel_path.exists():
        return pd.read_parquet(base_path), pd.read_parquet(panel_path)
    # One preceding year supplies trailing dividends; no backfill from future dates.
    warmup = (pd.Timestamp(start) - pd.Timedelta(days=370)).strftime("%Y%m%d")
    index = data.index_close(pair.index_code, warmup, end)
    etf = data.etf_close(pair.etf_code, warmup, end)
    tr = data.pro().index_daily(ts_code=pair.tr_code, start_date=warmup, end_date=end)
    tr["trade_date"] = pd.to_datetime(tr.trade_date)
    combined = index.merge(tr[["trade_date", "close"]].rename(columns={"close": "total_return_index"}), on="trade_date", validate="one_to_one").sort_values("trade_date")
    yield_component = combined.total_return_index.pct_change(fill_method=None) - combined.spot.pct_change(fill_method=None)
    combined["div_yield"] = yield_component.rolling(244, min_periods=61).sum().clip(lower=0)
    base = combined[["trade_date", "spot", "div_yield"]].merge(etf, on="trade_date", validate="one_to_one").set_index("trade_date")
    base = base.loc[pd.Timestamp(start):pd.Timestamp(end)]
    family = pair.fut_code.split(".")[0]
    selected = basic.loc[(basic.fut_code == family) & (basic.list_date <= pd.Timestamp(end)) & (basic.delist_date >= pd.Timestamp(start))]
    parts = []
    for contract in selected.itertuples():
        raw = data.pro().fut_daily(ts_code=contract.ts_code, start_date=start, end_date=end)
        time.sleep(.15)
        if raw.empty:
            continue
        raw["trade_date"] = pd.to_datetime(raw.trade_date)
        raw["contract"] = contract.ts_code
        raw["dte"] = (contract.delist_date - raw.trade_date).dt.days
        raw = raw.rename(columns={"close": "fut_close"})
        parts.append(raw[["trade_date", "contract", "fut_close", "dte"]])
    if not parts or base.empty:
        raise ValueError(f"Incomplete data for {family}")
    panel = pd.concat(parts).sort_values(["trade_date", "dte", "contract"])
    base.to_parquet(base_path)
    panel.to_parquet(panel_path, index=False)
    return base, panel


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="20250101")
    parser.add_argument("--end", default="20260930")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    directory = ROOT / "data" / f"accounting_{args.start}_{args.end}"
    directory.mkdir(parents=True, exist_ok=True)
    basic_path = directory / "contract_metadata.parquet"
    if basic_path.exists():
        basic = pd.read_parquet(basic_path)
    elif not args.offline:
        basic = data.pro().fut_basic(exchange="CFFEX", fut_type="1")
        for column in ("list_date", "delist_date"):
            basic[column] = pd.to_datetime(basic[column], format="%Y%m%d", errors="coerce")
        basic.to_parquet(basic_path, index=False)
    else:
        raise FileNotFoundError("Run once online to create the input snapshot")
    out = ROOT / "results" / "accounting_audit"
    out.mkdir(parents=True, exist_ok=True)
    rows, provenance = [], []
    for pair in PAIRS:
        if args.offline and not all((directory / f"{pair.fut_code}_{part}.parquet").exists() for part in ("base", "contracts")):
            raise FileNotFoundError(f"Missing input snapshot for {pair.name}")
        base, panel = fetch_inputs(pair, args.start, args.end, directory, basic)
        provenance.append({"pair": pair.name, "start": str(base.index.min().date()), "end": str(base.index.max().date()), "dates": len(base), "contracts": panel.contract.nunique(), "futures_rows": len(panel)})
        for short in (False, True):
            for funding in (0., .06):
                settings = replace(AuditSettings(), allow_short=short, funding_rate=funding)
                ledger = run_ledger(base, panel, settings)
                reconciliation = ledger.gross_pnl - ledger.execution_cost - ledger.funding_cost - ledger.borrow_cost
                np.testing.assert_allclose(ledger.net_pnl, reconciliation, atol=1e-12)
                np.testing.assert_allclose(ledger.equity, 1 + settings.margin_rate + ledger.net_pnl.cumsum(), atol=1e-12)
                label = f"{pair.fut_code}_short{int(short)}_funding{funding:g}"
                ledger.to_csv(out / f"{label}.csv", index=False)
                rows.append({"pair": pair.name, "allow_short": short, "funding_rate": funding,
                    "entries": int((ledger.event == "entry").sum()), "gross_pnl": ledger.gross_pnl.sum(),
                    "execution_cost": ledger.execution_cost.sum(), "funding_cost": ledger.funding_cost.sum(),
                    "borrow_cost": ledger.borrow_cost.sum(), "net_pnl": ledger.net_pnl.sum(),
                    "return_on_initial_capital": ledger.nav.iloc[-1] - 1,
                    "max_margin_scenario": ledger.required_margin_scenario.max()})
        print(f"{pair.name}: {len(base)} dates, {panel.contract.nunique()} contracts", flush=True)
    summary = pd.DataFrame(rows)
    summary.to_csv(out / "summary.csv", index=False)
    metadata = {"requested_start": args.start, "requested_end": args.end, "inputs": provenance,
        "base_settings": asdict(AuditSettings()), "input_directory": directory.relative_to(ROOT).as_posix(),
        "source": "Tushare index_daily/fund_daily/fund_adj/fut_daily/fut_basic",
        "contract_calendar": "fut_basic delist_date; next-session exit scheduled across holidays; base dates serve as the known session calendar"}
    (out / "provenance.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    report = "# Fixed-quantity accounting audit / 固定数量逐合约记账检验\n\n"
    report += pd.DataFrame(provenance).to_markdown(index=False) + "\n\n" + summary.to_markdown(index=False, floatfmt=".6f")
    report += "\n\n信号在 t 日收盘形成，在下一交易日收盘执行，并始终持有同一合约直至退出；持有期按开仓时确定的 ETF 复权单位与期货价格单位逐日计价。分红仅由 ETF 复权腿体现，估计股息率只影响信号，不另计入盈亏。合约候选来自真实上市/最后交易日，不仅限于后来成为主力的合约。持仓行情缺失直接报错。\n\n"
    report += "每次两腿各用 1 单位初始名义本金，不复投。初始资金展示口径为 1+12% 保证金缓冲；12% 是敏感性假设，非实际交易所保证金。资金占用按 0/6% 年率对开仓名义本金、融券按 6% 对上一观察日 ETF 市值，按实际自然日计费。费用按两腿实际成交名义额收取，尾部未平仓强制扣平仓成本。逐日恒等式和累计权益已由脚本断言核验。\n\n"
    report += "固定数量结果与历史按两腿日收益率相减的连续再平衡代理不直接等价；这里单独存放补充结果。收盘成交仍是代理，未计整数手、保证金追缴、真实券源、买卖盘口和冲击容量。Track A 期货 L2 与 Track B Hummingbot 实际部署仍需相应数据/运行环境，本次没有伪造撮合或纸面成交。\n\n"
    report += "复跑：`python track0_empirical/run_accounting_audit.py --offline`；首次去掉 --offline 并设置 TUSHARE_TOKEN。输入快照保存在 data/accounting_起止日期。\n"
    (out / "report.md").write_text(report, encoding="utf-8")
    print(summary.to_string(index=False))


if __name__ == "__main__":
    main()
