#!/usr/bin/env python3
"""SFC 周度空头 × CCASS 集中度事件研究（2025 发现 / 2026 验证）。

事件：
- short_surge：本周报告空头/已发行股本 较上周 +2pct 以上；
- squeeze_setup：空头/已发行 >=5% 且 CCASS 剔除南向后前5大占比 >=50%；
- squeeze_surge：两者同时。

对每个事件，匹配同日同行业、市值/前期收益最接近的 5 只非事件股，
算事件后 5/20 日超额（从信号日收盘起算，信号日=报告日后第一个交易日）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend.scripts import ccass_factor_lab as lab  # noqa: E402

OUT_REL = "6_ml_datasets/ccass_factor_lab/short_event"
N_MATCH = 5


def _out_dir() -> Path:
    d = lab._root() / OUT_REL
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_sfc() -> pd.DataFrame:
    frames = []
    for f in sorted((lab._root() / "2_base_sector" / "sfc_short_positions").glob("dt=*/data.parquet")):
        d = pd.read_parquet(f)
        d["report_date"] = pd.to_datetime(d["Date"], format="%d/%m/%Y", errors="coerce").astype("datetime64[ns]")
        d["short_shares"] = pd.to_numeric(
            d["Aggregated Reportable Short Positions (Shares)"], errors="coerce"
        )
        d["short_value"] = pd.to_numeric(
            d["Aggregated Reportable Short Positions (HK$)"], errors="coerce"
        )
        frames.append(d[["report_date", "symbol", "short_shares", "short_value"]])
    d = pd.concat(frames, ignore_index=True).dropna(subset=["report_date", "symbol"])
    return d.drop_duplicates(["report_date", "symbol"]).sort_values(["symbol", "report_date"])


def load_panel() -> tuple[pd.DataFrame, pd.DataFrame]:
    panel = pd.read_parquet(lab._out_dir() / "panel.parquet")
    panel["log_mcap"] = np.log(
        (panel["close_raw"] * panel["issued"]).where(
            (panel["close_raw"] > 0) & (panel["issued"] > 0)
        )
    )
    cols = ["date", "stock_code", "close_adj", "issued", "industry", "log_mcap",
            "ret20", "ex_south_top5_pct"]
    p = panel[cols].copy()
    close = p.pivot(index="date", columns="stock_code", values="close_adj").sort_index()
    return p, close


def build_events(sfc: pd.DataFrame, p: pd.DataFrame) -> pd.DataFrame:
    # 已发行股本：用信号日附近最近一条 panel 记录
    issued = p[["date", "stock_code", "issued"]].dropna().sort_values("date").copy()
    issued["date"] = pd.to_datetime(issued["date"]).astype("datetime64[ns]")
    issued = issued.rename(columns={"stock_code": "symbol"})
    s = pd.merge_asof(
        sfc.sort_values("report_date"),
        issued.sort_values("date"),
        left_on="report_date",
        right_on="date",
        by="symbol",
        direction="backward",
        tolerance=pd.Timedelta(days=10),
    )
    s["short_pct"] = s["short_shares"] / s["issued"].replace(0, np.nan)
    s = s.sort_values(["symbol", "report_date"])
    s["prev_pct"] = s.groupby("symbol")["short_pct"].shift(1)
    s["d_pct"] = s["short_pct"] - s["prev_pct"]
    return s.dropna(subset=["short_pct"])


def main() -> int:
    sfc = load_sfc()
    panel, close = load_panel()
    sfc = build_events(sfc, panel)
    dates = pd.DatetimeIndex(sorted(panel["date"].unique()))
    # 信号日 = 报告日后第一个交易日
    pos = np.searchsorted(dates.values, sfc["report_date"].values, side="right")
    valid = pos < len(dates)
    sfc = sfc.loc[valid].copy()
    sfc["signal_date"] = dates[pos[valid]]

    # 合并信号日特征
    sig = panel.rename(columns={"date": "signal_date"})
    sfc = sfc.merge(
        sig[["signal_date", "stock_code", "industry", "log_mcap", "ret20",
             "ex_south_top5_pct"]],
        left_on=["signal_date", "symbol"],
        right_on=["signal_date", "stock_code"],
        how="inner",
    )
    sfc["short_surge"] = sfc["d_pct"] >= 0.02
    sfc["squeeze_setup"] = (sfc["short_pct"] >= 0.05) & (sfc["ex_south_top5_pct"] >= 0.05)
    sfc["squeeze_surge"] = sfc["short_surge"] & sfc["squeeze_setup"]

    # 事件后收益：从信号日收盘起算
    rets = {}
    for h in (5, 20):
        fwd = close.shift(-h) / close - 1.0
        rets[h] = fwd

    rows = []
    by_signal = {}
    for _d, _g in panel.groupby("date"):
        by_signal[_d] = _g
    for ev_type in ("short_surge", "squeeze_setup", "squeeze_surge"):
        ev = sfc.loc[sfc[ev_type]].copy()
        for r in ev.itertuples(index=False):
            S = r.signal_date
            if S not in close.index or r.symbol not in close.columns:
                continue
            g = by_signal.get(S)
            if g is None or len(g) < lab.MIN_NAMES:
                continue
            peers = g.loc[
                (g["industry"] == r.industry)
                & (g["stock_code"] != r.symbol)
            ].dropna(subset=["log_mcap", "ret20"])
            if len(peers) < N_MATCH:
                continue
            score = (peers["log_mcap"] - r.log_mcap).abs().rank() + (
                peers["ret20"] - r.ret20
            ).abs().rank()
            peers = peers.assign(_s=score).nsmallest(N_MATCH, "_s")
            rec = {"event": ev_type, "date": S, "symbol": r.symbol,
                   "year": S.year, "short_pct": r.short_pct, "d_pct": r.d_pct}
            for h in (5, 20):
                if S not in rets[h].index or r.symbol not in rets[h].columns:
                    rec[f"exc{h}"] = np.nan
                    continue
                own = rets[h].loc[S, r.symbol]
                ctrl = rets[h].loc[S, peers["stock_code"]].mean()
                rec[f"exc{h}"] = float(own - ctrl) if pd.notna(own) else np.nan
            rows.append(rec)
    d = pd.DataFrame(rows)
    d.to_parquet(_out_dir() / "events.parquet", index=False)

    summary = {}
    for ev in d["event"].unique():
        summary[ev] = {}
        for year, g in d[d["event"] == ev].groupby("year"):
            summary[ev][str(year)] = {"events": int(len(g))}
            for h in (5, 20):
                x = g[f"exc{h}"].dropna()
                summary[ev][str(year)][f"exc{h}_bp"] = float(x.mean() * 1e4) if len(x) else None
                summary[ev][str(year)][f"t{h}"] = (
                    float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x))))
                    if len(x) > 2 and x.std(ddof=1) > 0 else None
                )
                summary[ev][str(year)][f"pos{h}"] = float((x > 0).mean()) if len(x) else None
    out = {"summary": summary, "events": int(len(d))}
    (_out_dir() / "result.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
