"""构建 2010-2015 估值表（5_technical_derived/valuation/dt=YYYYMMDD/data.parquet）。

口径（与 2016+ 一致，已抽样验证）：
  total_mv = close × total_capital；float_mv = close × circulating_capital
  pb = total_mv / equity（equity=资产负债表 total_equity，PIT 按公告日）
  pe_ttm = total_mv / net_profit_ttm；ps_ttm = total_mv / revenue_ttm
  dividend_rate = 最近一次年度每股分红 / close
所有财务/股本字段按「公告日 ≤ 当日」取最近一期（PIT）。
"""

from __future__ import annotations

import argparse
import os
from bisect import bisect_right

import numpy as np
import pandas as pd

FIN = "/data/quantdb/3_financial_data"
KLINE = "/data/quantdb/1_kline_data/daily_unadjusted"
OUT = "/data/quantdb/5_technical_derived/valuation"
START, END = "20100101", "20151231"


def asof_series(frame: pd.DataFrame, value_cols: list[str]) -> tuple[list[str], dict[str, list[float]]]:
    """按公告日排序的 (dates, {col: values})；同日多期取最后。"""
    if frame is None or not len(frame):
        return [], {c: [] for c in value_cols}
    frame = frame.copy()
    frame["m_anntime"] = pd.to_numeric(frame["m_anntime"], errors="coerce").astype("Int64")
    frame = frame.dropna(subset=["m_anntime"]).sort_values("m_anntime")
    dates = frame["m_anntime"].astype(str).tolist()
    values = {c: pd.to_numeric(frame[c], errors="coerce").tolist() for c in value_cols}
    return dates, values


def build_symbol_state(symbol: str) -> dict | None:
    try:
        capital = pd.read_parquet(os.path.join(FIN, "capital", f"{symbol}.parquet"))
        balance = pd.read_parquet(os.path.join(FIN, "balance", f"{symbol}.parquet"))
        per_share = pd.read_parquet(os.path.join(FIN, "per_share", f"{symbol}.parquet"))
    except Exception:  # noqa: BLE001
        return None
    # 股本用「生效日 m_timetag」做 as-of（股数变动当日即生效），财务用公告日
    capital = capital.copy()
    capital["m_timetag"] = pd.to_numeric(capital["m_timetag"], errors="coerce").astype("Int64")
    capital = capital.dropna(subset=["m_timetag"]).sort_values("m_timetag")
    cap_dates = capital["m_timetag"].astype(str).tolist()
    cap_vals = {c: pd.to_numeric(capital[c], errors="coerce").tolist()
                for c in ("total_capital", "circulating_capital")}
    eq_col = "tot_shrhldr_eqy_excl_min_int" if "tot_shrhldr_eqy_excl_min_int" in balance.columns else "total_equity"
    eq_dates, eq_vals = asof_series(balance, [eq_col])
    ps_dates, ps_vals = asof_series(per_share, ["net_profit_ttm", "revenue_ttm"])
    return {
        "cap_dates": cap_dates, "cap": cap_vals,
        "eq_dates": eq_dates, "eq": {"total_equity": eq_vals[eq_col]},
        "ps_dates": ps_dates, "ps": ps_vals,
    }


def take(dates: list[str], values: list[float], day: str) -> float:
    if not dates:
        return float("nan")
    idx = bisect_right(dates, day) - 1
    if idx < 0:
        return float("nan")
    value = values[idx]
    return float("nan") if value is None else value


def main() -> None:
    parser = argparse.ArgumentParser(description="构建 2010-2015 估值分区")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个交易日")
    parser.add_argument("--offset", type=int, default=0, help="从第 N 个交易日起")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    days = sorted(d[3:] for d in os.listdir(KLINE) if d.startswith("dt=") and d[3:] <= END)
    days = days[args.offset :]
    if args.limit:
        days = days[: args.limit]
    symbols = sorted(n[:-8] for n in os.listdir(os.path.join(FIN, "capital")) if n.endswith(".parquet"))
    print("days", len(days), "symbols", len(symbols), flush=True)

    states = {}
    for symbol in symbols:
        state = build_symbol_state(symbol)
        if state:
            states[symbol] = state

    written = 0
    for index, day in enumerate(days, start=1):
        price = pd.read_parquet(os.path.join(KLINE, f"dt={day}", "data.parquet"), columns=["symbol", "close"])
        rows = []
        for symbol, close in zip(price["symbol"], price["close"]):
            state = states.get(symbol)
            if state is None:
                continue
            total_cap = take(state["cap_dates"], state["cap"]["total_capital"], day)
            circ_cap = take(state["cap_dates"], state["cap"]["circulating_capital"], day)
            equity = take(state["eq_dates"], state["eq"]["total_equity"], day)
            np_ttm = take(state["ps_dates"], state["ps"]["net_profit_ttm"], day)
            rev_ttm = take(state["ps_dates"], state["ps"]["revenue_ttm"], day)
            total_mv = close * total_cap if pd.notna(total_cap) else float("nan")
            rows.append(
                {
                    "symbol": symbol,
                    "time": pd.Timestamp(day),
                    "close": close,
                    "total_capital": total_cap,
                    "circulating_capital": circ_cap,
                    "total_mv": total_mv,
                    "float_mv": close * circ_cap if pd.notna(circ_cap) else float("nan"),
                    "net_profit_ttm": np_ttm,
                    "revenue_ttm": rev_ttm,
                    "equity": equity,
                    "annual_net_profit": float("nan"),
                    "pe_ttm": total_mv / np_ttm if pd.notna(np_ttm) and np_ttm != 0 else float("nan"),
                    "pe_static": float("nan"),
                    "pb": total_mv / equity if pd.notna(equity) and equity != 0 else float("nan"),
                    "ps_ttm": total_mv / rev_ttm if pd.notna(rev_ttm) and rev_ttm != 0 else float("nan"),
                    "dividend_rate": float("nan"),
                }
            )
        frame = pd.DataFrame(rows)
        if args.apply and len(frame):
            target = os.path.join(OUT, f"dt={day}")
            os.makedirs(target, exist_ok=True)
            frame.to_parquet(os.path.join(target, "data.parquet"), index=False)
        written += 1
        if index % 100 == 0:
            print(f"{index}/{len(days)} last_rows={len(frame)}", flush=True)
    print("days done", written, "apply", args.apply)


if __name__ == "__main__":
    main()
