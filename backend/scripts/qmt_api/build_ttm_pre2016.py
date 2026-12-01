"""计算 2010-2015 的 TTM（per_share 表），并用 2016 重叠期验证公式。

可用字段：revenue_ttm、net_profit_parent_ttm、operating_cf_ttm、investing_cf_ttm、
net_cash_flow_ttm。缺字段（net_profit_ttm 含少数股东、deducted_net_profit_ttm）留空，
需东财全字段回填后再补。
"""

from __future__ import annotations

import argparse
import os

import pandas as pd

FIN = "/data/quantdb/3_financial_data"
PS_COLS = ["m_timetag", "m_anntime", "net_profit_ttm", "revenue_ttm", "operating_cf_ttm",
           "net_profit_parent_ttm", "deducted_net_profit_ttm", "net_cash_flow_ttm",
           "investing_cf_ttm", "Symbol"]
FLOWS = {
    "revenue_ttm": ("income", "revenue"),
    "net_profit_parent_ttm": ("income", "net_profit_excl_min_int_inc"),
    "operating_cf_ttm": ("cashflow", "net_cash_flows_oper_act"),
    "investing_cf_ttm": ("cashflow", "net_cash_flows_inv_act"),
    "net_cash_flow_ttm": ("cashflow", "net_incr_cash_cash_equ"),
}


def load_quarterly(symbol: str) -> pd.DataFrame:
    inc = pd.read_parquet(os.path.join(FIN, "income", f"{symbol}.parquet"))
    cf = pd.read_parquet(os.path.join(FIN, "cashflow", f"{symbol}.parquet"))
    inc["m_timetag"] = inc["m_timetag"].astype(str).str[:8]
    cf["m_timetag"] = cf["m_timetag"].astype(str).str[:8]
    keep_inc = inc[["m_timetag", "m_anntime", "revenue", "net_profit_excl_min_int_inc"]]
    keep_cf = cf[["m_timetag", "net_cash_flows_oper_act", "net_cash_flows_inv_act", "net_incr_cash_cash_equ"]]
    df = keep_inc.merge(keep_cf, on="m_timetag", how="outer").sort_values("m_timetag")
    return df.reset_index(drop=True)


def _ytd_ttm(df: pd.DataFrame, col: str) -> pd.Series:
    """现金流是 YTD：TTM(t)=上年年报 + 本年YTD − 上年同期YTD；Q4 即年报。"""
    if col not in df.columns:
        return pd.Series(float("nan"), index=df.index)
    lookup = dict(zip(df["m_timetag"], df[col]))
    out = []
    for tag, value in zip(df["m_timetag"], df[col]):
        tag = str(tag)
        if len(tag) != 8 or not tag.isdigit():
            out.append(float("nan"))
            continue
        year, quarter = tag[:4], tag[4:]
        if quarter == "1231":
            out.append(value)
            continue
        fy_prev = lookup.get(f"{int(year)-1}1231")
        ytd_prev = lookup.get(f"{int(year)-1}{quarter}")
        if pd.notna(fy_prev) and pd.notna(ytd_prev) and pd.notna(value):
            out.append(fy_prev + value - ytd_prev)
        else:
            out.append(float("nan"))
    return pd.Series(out, index=df.index)


def build_ttm(df: pd.DataFrame) -> pd.DataFrame:
    out = df[["m_timetag", "m_anntime"]].copy()
    # 利润表：单季 → 滚动 4 季
    for target, source in (("revenue_ttm", "revenue"),
                           ("net_profit_parent_ttm", "net_profit_excl_min_int_inc")):
        out[target] = df[source].rolling(4, min_periods=4).sum() if source in df.columns else float("nan")
    # 现金流：YTD 口径
    for target, source in (("operating_cf_ttm", "net_cash_flows_oper_act"),
                           ("investing_cf_ttm", "net_cash_flows_inv_act"),
                           ("net_cash_flow_ttm", "net_incr_cash_cash_equ")):
        out[target] = _ytd_ttm(df, source)
    out["net_profit_ttm"] = float("nan")
    out["deducted_net_profit_ttm"] = float("nan")
    return out


def validate_2016(symbol: str) -> dict | None:
    df = load_quarterly(symbol)
    ttm = build_ttm(df)
    ttm["m_timetag"] = ttm["m_timetag"].astype(str)
    qdb = pd.read_parquet(os.path.join(FIN, "per_share", f"{symbol}.parquet"))
    qdb["m_timetag"] = qdb["m_timetag"].astype(str)
    merged = ttm.merge(qdb, on="m_timetag", suffixes=("_calc", "_qdb"))
    sub = merged[merged["m_timetag"].str.startswith("2016")]
    if not len(sub):
        return None
    result = {"symbol": symbol, "rows": len(sub)}
    for field in FLOWS:
        a = pd.to_numeric(sub[f"{field}_calc"], errors="coerce")
        b = pd.to_numeric(sub[f"{field}_qdb"], errors="coerce")
        mask = a.notna() & b.notna() & (b.abs() > 1)
        if mask.any():
            rel = ((a - b).abs() / b.abs())[mask]
            result[f"{field}_max_rel"] = round(float(rel.max()), 6)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="TTM 计算（2010-2015）")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    symbols = sorted(n[:-8] for n in os.listdir(os.path.join(FIN, "per_share")) if n.endswith(".parquet"))
    if args.limit:
        symbols = symbols[: args.limit]
    if args.validate:
        checked = 0
        for symbol in symbols:
            try:
                row = validate_2016(symbol)
            except Exception:  # noqa: BLE001
                continue
            if row:
                checked += 1
                if checked <= 10:
                    print(row)
        print("validated symbols", checked)
        return

    written = 0
    for symbol in symbols:
        try:
            df = load_quarterly(symbol)
        except Exception:  # noqa: BLE001
            continue
        ttm = build_ttm(df)
        pre = ttm[ttm["m_timetag"] < "20160101"].copy()
        if not len(pre):
            continue
        pre["Symbol"] = symbol
        pre["m_timetag"] = pre["m_timetag"].astype(str).str[:8]
        pre["m_anntime"] = pd.to_numeric(pre["m_anntime"], errors="coerce").astype("Int64")
        path = os.path.join(FIN, "per_share", f"{symbol}.parquet")
        old = pd.read_parquet(path)
        old["m_timetag"] = old["m_timetag"].astype(str).str[:8]
        old["m_anntime"] = pd.to_numeric(old["m_anntime"], errors="coerce").astype("Int64")
        keep = old[old["m_timetag"] >= "20160101"]
        merged = pd.concat([pre[PS_COLS], keep[PS_COLS]], ignore_index=True)
        merged = merged.drop_duplicates(subset=["m_timetag"], keep="last")
        merged = merged.sort_values("m_timetag", ignore_index=True)
        if args.apply:
            merged.to_parquet(path, index=False)
        written += 1
    print("symbols processed", written, "apply", args.apply)


if __name__ == "__main__":
    main()
