"""2016 年前历史数据审计（只读）。按阶段输出报告到 /data/exports/history_audit_20261118.json。

阶段：
  universe   —— 每年末 baostock 在册名单 vs 我们的面板
  prices     —— 抽样标的与 baostock 的收盘/成交量对账
  integrity  —— OHLC 合法性、重复行、缺失交易日
  jumps      —— 隔夜跳变归因（涨跌停/除权/停复牌）
  dividends  —— QMT 逐次因子 vs QuantDB 重叠段（2016+）
  pit        —— 财务公告日 PIT 检查
  seam       —— 前复权 2016 边界连续性
"""

from __future__ import annotations

import argparse
import json
import os

import pandas as pd

QUANTDB = "/data/quantdb"
KLINE = os.path.join(QUANTDB, "1_kline_data")
FACTORS = os.path.join(QUANTDB, "3_financial_data", "dividend_factors")
ST_PATH = os.path.join(QUANTDB, "2_base_sector", "st_history.parquet")
ADJ_FACTORS = "/data/quantdb_backfill/qmt_adj_ext/factors.parquet"
DELISTED = "/data/quantdb_backfill/refdata/delisted.parquet"
OUT = "/data/exports/history_audit_20261118.json"
YEARS = ("2010", "2011", "2012", "2013", "2014", "2015")


def partitions(kind: str = "daily_unadjusted", cutoff: str = "20151231") -> list[str]:
    root = os.path.join(KLINE, kind)
    return sorted(d[3:] for d in os.listdir(root) if d.startswith("dt=") and d[3:] <= cutoff)


def load_day(day: str, kind: str = "daily_unadjusted", columns=None) -> pd.DataFrame:
    return pd.read_parquet(os.path.join(KLINE, kind, f"dt={day}", "data.parquet"), columns=columns)


def year_ends(days: list[str]) -> dict[str, str]:
    out = {}
    for year in YEARS:
        in_year = [d for d in days if d.startswith(year)]
        if in_year:
            out[year] = in_year[-1]
    return out


def baostock_all_stock(day: str) -> dict[str, str]:
    """当日 A 股名单（剔除指数与 B 股），返回 {code: tradeStatus}。"""
    import baostock as bs

    rs = bs.query_all_stock(day=f"{day[:4]}-{day[4:6]}-{day[6:]}")
    out: dict[str, str] = {}
    while rs.error_code == "0" and rs.next():
        row = rs.get_row_data()
        code = row[0]
        status = row[1] if len(row) > 1 else "1"
        prefix, _, number = code.partition(".")
        if prefix == "sh" and number[:3] in {"600", "601", "603", "605", "688", "689"}:
            out[f"{number}.SH"] = status
        elif prefix == "sz" and number[:3] in {"000", "001", "002", "003", "300", "301"}:
            out[f"{number}.SZ"] = status
    return out


def stage_universe(report: dict) -> None:
    import baostock as bs

    days = partitions()
    ends = year_ends(days)
    bs.login()
    try:
        for year, day in ends.items():
            listing = baostock_all_stock(day)
            expected_tradable = {c for c, s in listing.items() if s == "1"}
            expected_all = set(listing)
            have = set(load_day(day, columns=["symbol"]).symbol.astype(str))
            missing = sorted(expected_tradable - have)
            report["universe"][year] = {
                "day": day,
                "baostock_all": len(expected_all),
                "baostock_tradable": len(expected_tradable),
                "ours": len(have),
                "coverage_pct": round(100 * len(expected_tradable & have) / max(1, len(expected_tradable)), 2),
                "missing_vs_tradable": len(missing),
                "missing_sample": missing[:20],
            }
            print(year, day, "tradable", len(expected_tradable), "ours", len(have), "coverage",
                  report["universe"][year]["coverage_pct"], flush=True)
    finally:
        bs.logout()


def stage_prices(report: dict, sample: int = 60) -> None:
    import baostock as bs

    symbols = sorted(set(load_day("20151231", columns=["symbol"]).symbol.astype(str)))
    rng = pd.Series(symbols).sample(n=min(sample, len(symbols)), random_state=42).tolist()
    wanted = set(rng)
    # 一次扫描所有分区，收集抽样标的（避免 1456×60 次文件读）
    rows = []
    for day in partitions():
        frame = load_day(day)
        part = frame[frame.symbol.isin(wanted)][["symbol", "close", "volume"]]
        if len(part):
            part = part.assign(date=day)
            rows.append(part)
    ours = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["symbol", "date", "close", "volume"])

    results = []
    bs.login()
    try:
        for symbol in rng:
            code = ("sh." if symbol.endswith(".SH") else "sz.") + symbol.split(".")[0]
            rs = bs.query_history_k_data_plus(
                code, "date,close,volume", "2010-01-04", "2015-12-31", frequency="d", adjustflag="3"
            )
            data = []
            while rs.error_code == "0" and rs.next():
                data.append(rs.get_row_data())
            if not data:
                continue
            theirs = pd.DataFrame(data, columns=["date", "bclose", "bvolume"])
            theirs["date"] = theirs["date"].str.replace("-", "", regex=False)
            theirs["bclose"] = pd.to_numeric(theirs["bclose"], errors="coerce")
            theirs["bvolume"] = pd.to_numeric(theirs["bvolume"], errors="coerce")
            mine = ours[ours.symbol == symbol]
            if not len(mine):
                continue
            merged = mine.merge(theirs, on="date", how="inner")
            if not len(merged):
                continue
            close_diff = (merged.close - merged.bclose).abs()
            vol_rel = ((merged.volume - merged.bvolume).abs() / merged.bvolume.replace(0, pd.NA)).dropna()
            results.append(
                {
                    "symbol": symbol,
                    "days": len(merged),
                    "close_mismatch": int((close_diff > 1e-6).sum()),
                    "close_max_abs_diff": float(close_diff.max()),
                    "volume_rel_p99": float(vol_rel.quantile(0.99)) if len(vol_rel) else None,
                }
            )
            print(symbol, len(merged), "mismatch", results[-1]["close_mismatch"], flush=True)
    finally:
        bs.logout()
    report["prices"] = {
        "symbols": len(results),
        "days": int(sum(r["days"] for r in results)),
        "close_mismatch_total": int(sum(r["close_mismatch"] for r in results)),
        "close_max_abs_diff": max((r["close_max_abs_diff"] for r in results), default=None),
        "volume_rel_p99_max": max((r["volume_rel_p99"] or 0 for r in results), default=None),
        "detail": results,
    }


def stage_integrity(report: dict) -> None:
    days = partitions()
    bad_ohlc = dupes = 0
    rows = 0
    samples = []
    for day in days:
        frame = load_day(day)
        rows += len(frame)
        bad = frame[
            (frame.high < frame.low)
            | (frame.high < frame.open)
            | (frame.high < frame.close)
            | (frame.low > frame.open)
            | (frame.low > frame.close)
            | (frame.close <= 0)
            | (frame.volume <= 0)
        ]
        bad_ohlc += len(bad)
        if len(bad) and len(samples) < 20:
            samples.extend(
                {"date": day, **row}
                for row in bad.head(5)[["symbol", "open", "high", "low", "close", "volume"]].to_dict("records")
            )
        dupes += int(frame.duplicated(subset=["symbol"]).sum())
    report["integrity"] = {
        "days": len(days),
        "rows": rows,
        "bad_ohlc": bad_ohlc,
        "duplicate_rows": dupes,
        "sample": samples[:20],
    }


def stage_jumps(report: dict, tolerance_pp: float = 0.5) -> None:
    days = partitions()
    st = pd.read_parquet(ST_PATH)
    st_map = {f"{r.symbol}|{r.date}": r.is_st for r in st.itertuples()}
    events = pd.read_parquet(ADJ_FACTORS) if os.path.exists(ADJ_FACTORS) else pd.DataFrame()
    event_map = set(zip(events.symbol, events.ex_date)) if len(events) else set()
    anomalies = []
    total = 0
    prev = None
    for day in days:
        frame = load_day(day)[["symbol", "close"]].set_index("symbol")["close"]
        if prev is not None:
            prev_day, prev_close, prev_days = prev
            common = prev_close.index.intersection(frame.index)
            ratio = frame[common] / prev_close[common]
            for symbol, value in ratio.items():
                if not (value > 0):
                    continue
                total += 1
                is_st = st_map.get(f"{symbol}|{day}") == "1"
                limit = 0.05 if is_st else 0.10
                if abs(value - 1) <= limit + tolerance_pp / 100:
                    continue
                gap = (pd.Timestamp(day) - pd.Timestamp(prev_day)).days
                explained = (symbol, day) in event_map or gap > 5
                if not explained:
                    anomalies.append({"symbol": symbol, "date": day, "ratio": round(float(value), 4),
                                      "st": is_st})
        prev = (day, frame, None)
    report["jumps"] = {"checked": total, "anomalies": len(anomalies), "items": anomalies[:2000],
                       "sample": anomalies[:30]}


def stage_dividends(report: dict, sample: int = 100) -> None:
    factors = pd.read_parquet(ADJ_FACTORS) if os.path.exists(ADJ_FACTORS) else pd.DataFrame()
    if not len(factors):
        report["dividends"] = {"error": "缺少 QMT 因子文件"}
        return
    symbols = sorted(factors.symbol.unique())
    rng = pd.Series(symbols).sample(n=min(sample, len(symbols)), random_state=7).tolist()
    worst = []
    for symbol in rng:
        path = os.path.join(FACTORS, f"{symbol}.parquet")
        if not os.path.exists(path):
            continue
        qdb = pd.read_parquet(path)
        qdb = qdb[qdb.adj_factor.notna()].sort_values("time")
        if not len(qdb):
            continue
        qdb["date"] = qdb["time"].dt.strftime("%Y%m%d")
        ours = factors[factors.symbol == symbol][["ex_date", "factor"]]
        merged = ours.merge(qdb[["date", "adj_factor"]], left_on="ex_date", right_on="date", how="inner")
        if len(merged) < 2:
            continue
        qdb_ratio = merged.adj_factor / merged.adj_factor.shift(1)
        diff = (merged.factor - qdb_ratio).abs().dropna()
        if len(diff):
            worst.append({"symbol": symbol, "overlap_events": len(diff), "max_abs_diff": float(diff.max())})
    worst.sort(key=lambda r: r["max_abs_diff"], reverse=True)
    report["dividends"] = {"symbols": len(worst), "max_abs_diff": worst[0]["max_abs_diff"] if worst else None,
                           "worst": worst[:10]}


def stage_pit(report: dict, sample: int = 200) -> None:
    import glob

    files = sorted(glob.glob(os.path.join(QUANTDB, "3_financial_data", "balance", "*.parquet")))
    rng = pd.Series(files).sample(n=min(sample, len(files)), random_state=11).tolist()
    violations = []
    checked = 0
    for path in rng:
        df = pd.read_parquet(path, columns=["m_timetag", "m_anntime"])
        df = df[df.m_timetag < "20160101"] if df.m_timetag.dtype == object else df[pd.to_numeric(df.m_timetag, errors="coerce") < 20160101]
        if not len(df):
            continue
        tt = pd.to_numeric(df.m_timetag, errors="coerce")
        an = pd.to_numeric(df.m_anntime, errors="coerce")
        checked += len(df)
        bad = df[an < tt]
        if len(bad):
            violations.append({"file": os.path.basename(path), "rows": len(bad)})
    report["pit"] = {"rows_checked": checked, "violations": len(violations), "sample": violations[:10]}


def stage_seam(report: dict) -> None:
    a = load_day("20151231", "daily_forward")
    b = load_day("20160104", "daily_forward")
    merged = a.merge(b, on="symbol", suffixes=("_15", "_16"))
    ratio = merged.close_15 / merged.close_16
    report["seam"] = {
        "symbols": len(merged),
        "p1": round(float(ratio.quantile(0.01)), 4),
        "p50": round(float(ratio.median()), 4),
        "p99": round(float(ratio.quantile(0.99)), 4),
        "min": round(float(ratio.min()), 4),
        "max": round(float(ratio.max()), 4),
    }


STAGES = {
    "universe": stage_universe,
    "prices": stage_prices,
    "integrity": stage_integrity,
    "jumps": stage_jumps,
    "dividends": stage_dividends,
    "pit": stage_pit,
    "seam": stage_seam,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="2016 年前历史数据审计")
    parser.add_argument("--stages", default="all")
    parser.add_argument("--out", default=OUT)
    args = parser.parse_args()

    report: dict = {"universe": {}, "prices": {}, "integrity": {}, "jumps": {}, "dividends": {},
                    "pit": {}, "seam": {}}
    if os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as handle:
            report.update(json.load(handle))

    names = list(STAGES) if args.stages == "all" else [s.strip() for s in args.stages.split(",")]
    for name in names:
        print(f"== {name}", flush=True)
        STAGES[name](report)
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=1, default=str)
    print("saved", args.out)


if __name__ == "__main__":
    main()
