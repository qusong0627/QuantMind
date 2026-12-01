#!/usr/bin/env python3
"""利润表全字段回填（2016 前）：东财原始接口 → QuantDB ``3_financial_data/income``。

背景
----
2026-11-06 的刷新把利润表收窄成 18 列（``total_operating_cost`` / ``sale_expense``
/ ``tot_profit`` / ``inc_tax`` / ``actual_ann_dt`` 等全部消失），factor1300 的
财务因子、JKP 的会计因子、factor_dict 的 PIT 财务因子都因此断供。

本脚本只动 **2016 年前的报告期**（用户约束：现有 2016+ 数据不动）：

* 拉东财 ``lrbAjaxNew`` 原始 203 字段，映射回 QuantDB 规范列名（YTD 口径；
  ``revenue``/``oper_profit``/``net_profit_excl_min_int_inc``/``deducted_net_profit``
  按 QuantDB 惯例转单季）；
* ``actual_ann_dt`` = 东财 ``NOTICE_DATE``（真实公告日，修 PIT）；
* 与既有行合并：``m_timetag > 20151231`` 的原样保留（值不动），只重写 2016 前；
* 报告期窗口默认 2009-01-01 ~ 2015-12-31（2009 供 2010 年 TTM 预热）。

用法::

    python -m backend.scripts.qmt_api.backfill_income_full_pre2016 --workers 12
    python -m backend.scripts.qmt_api.backfill_income_full_pre2016 --offset 0 --limit 50
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd
import requests

from .financial_sources import EM_BASE, em_symbol

log = logging.getLogger("income_full")

INCOME_DIR = Path("/data/quantdb/3_financial_data/income")
UNIVERSE_GLOB = "/data/quantdb/1_kline_data/daily_unadjusted/dt=*/data.parquet"
DONE_PATH = Path("/data/quantdb_backfill/refdata/income_full_pre2016_done.json")
START_DT = "20090101"
END_DT = "20151231"

#: QuantDB 列 ← 东财原始字段（全部按东财 YTD 口径取值；单季列下面单独转换）
INCOME_FULL_MAP = {
    "revenue": "TOTAL_OPERATE_INCOME",
    "revenue_q": "TOTAL_OPERATE_INCOME",
    "oper_profit": "OPERATE_PROFIT",
    "net_profit_excl_min_int_inc": "PARENT_NETPROFIT",
    "deducted_net_profit": "DEDUCT_PARENT_NETPROFIT",
    "other_compreh_inc": "OTHER_COMPRE_INCOME",
    "tot_compreh_inc": "TOTAL_COMPRE_INCOME",
    "asset_disposal_income": "ASSET_DISPOSAL_INCOME",
    "continuing_operations_net_profit": "CONTINUED_NETPROFIT",
    "discontinued_operations_net_profit": "DISCONTINUED_NETPROFIT",
    "interest_expense": "INTEREST_EXPENSE",
    "interest_income": "INTEREST_INCOME",
    "research_expenses": "RESEARCH_EXPENSE",
    "total_operating_cost": "TOTAL_OPERATE_COST",
    "less_taxes_surcharges_ops": "OPERATE_TAX_ADD",
    "sale_expense": "SALE_EXPENSE",
    "less_gerl_admin_exp": "MANAGE_EXPENSE",
    "financial_expense": "FINANCE_EXPENSE",
    "less_impair_loss_assets": "ASSET_IMPAIRMENT_LOSS",
    "inc_tax": "INCOME_TAX",
    "tot_profit": "TOTAL_PROFIT",
    "other_income": "OTHER_INCOME",
    "s_fa_eps_basic": "BASIC_EPS",
    "s_fa_eps_diluted": "DILUTED_EPS",
    "plus_net_invest_inc": "INVEST_INCOME",
    "incl_inc_invest_assoc_jv_entp": "INVEST_JOINT_INCOME",
    "plus_non_oper_rev": "NONBUSINESS_INCOME",
    "less_non_oper_exp": "NONBUSINESS_EXPENSE",
    "net_profit_incl_min_int_inc": "NETPROFIT",
}

#: QuantDB 里按单季存的列（东财是 YTD，需要差分）
SINGLE_Q = (
    "revenue",
    "revenue_q",
    "oper_profit",
    "net_profit_excl_min_int_inc",
    "deducted_net_profit",
    "other_compreh_inc",
    "asset_disposal_income",
)

DATE_CACHE: dict[str, list[str]] = {}


def _load_done() -> set[str]:
    if DONE_PATH.exists():
        try:
            return set(json.loads(DONE_PATH.read_text(encoding="utf-8")).get("done") or [])
        except json.JSONDecodeError:
            return set()
    return set()


def _save_done(done: set[str]) -> None:
    DONE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DONE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"done": sorted(done), "ts": time.strftime("%F %T")},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DONE_PATH)


def pre2016_symbols() -> list[str]:
    import duckdb

    con = duckdb.connect()
    try:
        rows = con.execute(
            f"SELECT DISTINCT symbol FROM read_parquet('{UNIVERSE_GLOB}') "
            "WHERE time <= DATE '2015-12-31' ORDER BY symbol"
        ).fetchall()
    finally:
        con.close()
    syms = {r[0] for r in rows}
    for p in INCOME_DIR.glob("*.parquet"):
        syms.add(p.name[:-8])
    return sorted(s for s in syms if s)


def _get_json(url: str, params: dict, timeout: float) -> dict:
    """带重试的 GET（东财对高并发会 SSL 断连，重试 3 次退避）。"""
    last: Exception | None = None
    for attempt in range(3):
        try:
            return requests.get(url, params=params, timeout=timeout).json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise last  # type: ignore[misc]


def fetch_income_raw(symbol: str, timeout: float = 30.0) -> pd.DataFrame:
    """东财 lrbAjaxNew 原始逐报告期数据（未裁剪字段）。"""
    import akshare as ak

    module = importlib.import_module(ak.stock_balance_sheet_by_report_em.__module__)
    em_code = em_symbol(symbol)
    company_type = module._stock_balance_sheet_by_report_ctype_em(em_code)
    dates = DATE_CACHE.get(em_code)
    if dates is None:
        resp = _get_json(
            EM_BASE + "lrbDateAjaxNew",
            {"companyType": company_type, "reportDateType": "0", "code": em_code},
            timeout,
        )
        raw = resp.get("data") or []
        dates = [str(r.get("REPORT_DATE") if isinstance(r, dict) else r)[:10] for r in raw]
        dates = [d for d in dates if d and d != "None"]
        DATE_CACHE[em_code] = dates
    keep = [d for d in dates if START_DT <= d[:4] + d[5:7] + d[8:10] <= END_DT]
    if not keep:
        return pd.DataFrame()
    frames = []
    for i in range(0, len(keep), 5):
        chunk = keep[i : i + 5]
        payload = _get_json(
            EM_BASE + "lrbAjaxNew",
            {
                "companyType": company_type,
                "reportDateType": "0",
                "reportType": "1",
                "code": em_code,
                "dates": ",".join(chunk),
            },
            timeout,
        )
        raw = pd.DataFrame(payload.get("data") or [])
        if len(raw):
            frames.append(raw)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def map_income(raw: pd.DataFrame) -> pd.DataFrame:
    """东财原始 → QuantDB 全字段（2016 前报告期）。"""
    if raw.empty:
        return pd.DataFrame()
    out = pd.DataFrame(index=raw.index)
    out["m_timetag"] = pd.to_datetime(raw["REPORT_DATE"], errors="coerce").dt.strftime("%Y%m%d")
    out["m_anntime"] = pd.to_datetime(raw["NOTICE_DATE"], errors="coerce").dt.strftime("%Y%m%d")
    out["actual_ann_dt"] = out["m_anntime"]
    for qdb_col, em_col in INCOME_FULL_MAP.items():
        out[qdb_col] = pd.to_numeric(raw[em_col], errors="coerce") if em_col in raw.columns else float("nan")
    if "OPERATE_INCOME" in raw.columns:
        # 银行/保险/券商：营业总收入常为空，退回营业收入
        out["revenue"] = out["revenue"].fillna(pd.to_numeric(raw["OPERATE_INCOME"], errors="coerce"))
        out["revenue_q"] = out["revenue_q"].fillna(out["revenue"])
    # 少数股东损益（YTD）= 净利润(含少数) − 归母净利润；必须在单季差分之前算
    out["minority_int_inc"] = (
        out["net_profit_incl_min_int_inc"] - out["net_profit_excl_min_int_inc"]
    )
    out = out.dropna(subset=["m_timetag", "m_anntime"])
    out = out.sort_values(["m_timetag", "m_anntime"]).drop_duplicates("m_timetag", keep="first")
    out = out.reset_index(drop=True)

    # YTD → 单季（同一年内逐季差分；Q1 即 YTD）
    # QuantDB 存量里 m_timetag / m_anntime 都是字符串（YYYYMMDD），保持一致
    period_int = out["m_timetag"].astype(int)
    year = period_int // 10000
    quarter = (period_int // 100) % 100
    ytd = {c: out[c].copy() for c in SINGLE_Q}
    for c in SINGLE_Q:
        single = pd.Series(float("nan"), index=out.index)
        for i in out.index:
            if quarter[i] == 3:  # Q1（0331）
                single[i] = ytd[c][i]
                continue
            # 上一季报告期：Q2→Q1、Q3→Q2、Q4→Q3（Q1 跨年取上年 Q4）
            prev_period = _prev_quarter(int(period_int[i]))
            hit = out.index[period_int == prev_period]
            if len(hit) and not pd.isna(ytd[c][hit[0]]) and not pd.isna(ytd[c][i]):
                single[i] = ytd[c][i] - ytd[c][hit[0]]
        out[c] = single
    # EPS 单季：Q1=YTD；Q2-Q4 差分
    out["s_fa_eps_basic_q"] = _single_quarter_eps(out, "s_fa_eps_basic")
    out["m_timetag"] = out["m_timetag"].astype(str)
    out["m_anntime"] = out["m_anntime"].astype(str)
    out["actual_ann_dt"] = out["actual_ann_dt"].astype("Int64").astype(str)
    out.loc[out["actual_ann_dt"] == "<NA>", "actual_ann_dt"] = ""
    return out


def _prev_quarter(period: int) -> int:
    year, md = divmod(period, 10000)
    mm = md // 100
    if mm == 3:
        return (year - 1) * 10000 + 1231
    if mm == 6:
        return year * 10000 + 331
    if mm == 9:
        return year * 10000 + 630
    if mm == 12:
        return year * 10000 + 930
    return 0


def _single_quarter_eps(df: pd.DataFrame, col: str) -> pd.Series:
    eps = pd.to_numeric(df[col], errors="coerce")
    out = pd.Series(float("nan"), index=df.index)
    for i in df.index:
        period = int(df["m_timetag"][i])
        if (period // 100) % 100 == 3:
            out[i] = eps[i]
            continue
        hit = df.index[df["m_timetag"] == _prev_quarter(period)]
        if len(hit) and not pd.isna(eps[hit[0]]) and not pd.isna(eps[i]):
            out[i] = eps[i] - eps[hit[0]]
    return out


def write_symbol(symbol: str, new: pd.DataFrame) -> tuple[int, int]:
    """把 2016 前全字段行合并进既有文件；2016+ 行原样保留。"""
    path = INCOME_DIR / f"{symbol}.parquet"
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    if len(old) and "m_timetag" in old.columns:
        mask = pd.to_numeric(old["m_timetag"], errors="coerce") > int(END_DT)
        keep = old[mask]
        n_keep = len(keep)
    else:
        keep, n_keep = pd.DataFrame(), 0
    if len(new) and "Symbol" not in new.columns:
        new = new.copy()
        new["Symbol"] = symbol
    merged = pd.concat([new, keep], ignore_index=True) if len(keep) else new
    if merged.empty:
        return 0, 0
    merged = merged.sort_values("m_timetag").reset_index(drop=True)
    tmp = path.with_suffix(".parquet.tmp")
    merged.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    return len(new), n_keep


def process(symbol: str) -> tuple[str, str, int]:
    try:
        raw = fetch_income_raw(symbol)
        if raw.empty:
            return symbol, "empty", 0
        mapped = map_income(raw)
        if mapped.empty:
            return symbol, "empty", 0
        n_new, _ = write_symbol(symbol, mapped)
        return symbol, "ok", n_new
    except Exception as exc:  # noqa: BLE001
        return symbol, f"error:{type(exc).__name__}:{str(exc)[:80]}", 0


def main() -> None:
    ap = argparse.ArgumentParser(description="利润表全字段 2016 前回填")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--symbols", default="", help="逗号分隔（调试）")
    ap.add_argument("--resume", action="store_true", help="跳过 done 清单里的符号")
    ap.add_argument("--with-pre2016", action="store_true",
                    help="只处理已有 2016 前报告期的符号（补列时用）")
    ap.add_argument("--symbols-file", default="", help="符号清单文件（每行一个）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    syms = [s for s in args.symbols.split(",") if s]
    if args.symbols_file:
        syms += [ln.strip() for ln in Path(args.symbols_file).read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
    if not syms:
        syms = pre2016_symbols()
    if args.with_pre2016:
        keep = []
        for s in syms:
            path = INCOME_DIR / f"{s}.parquet"
            if not path.is_file():
                continue
            try:
                tags = pd.read_parquet(path, columns=["m_timetag"])["m_timetag"]
            except Exception:  # noqa: BLE001
                continue
            if (pd.to_numeric(tags, errors="coerce") <= int(END_DT)).any():
                keep.append(s)
        syms = keep
    done = _load_done() if args.resume else set()
    syms = [s for s in syms if s not in done][args.offset :]
    if args.limit:
        syms = syms[: args.limit]
    log.info("待处理 %d 个符号（workers=%d）", len(syms), args.workers)

    ok = empty = err = rows = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process, s): s for s in syms}
        for i, fut in enumerate(as_completed(futures), 1):
            symbol, status, n = fut.result()
            rows += n
            if status == "ok":
                ok += 1
                done.add(symbol)
            elif status == "empty":
                empty += 1
                done.add(symbol)
            else:
                err += 1
                log.warning("%s %s", symbol, status)
            if i % 200 == 0:
                log.info("%d/%d ok=%d empty=%d err=%d rows=%d %.0fs",
                         i, len(syms), ok, empty, err, rows, time.time() - t0)
                _save_done(done)
    _save_done(done)
    log.info("完成：ok=%d empty=%d err=%d 写入 %d 行，用时 %.0fs",
             ok, empty, err, rows, time.time() - t0)


if __name__ == "__main__":
    main()
