"""CCASS 因子面板（机构级研究底座，2026-11-14）。

输入（全部本地 parquet）：
- ``2_base_sector/ccass_top50/dt=*``（已修复百分比/节假日）
- ``2_base_sector/hsgt_south/dt=*``（南向全量）
- ``1_kline_data/daily_forward|daily_backward/dt=*``
- ``2_base_sector/ah_membership.parquet``、``ah_premium/dt=*``
- ``2_base_sector/sector/{symbol}.parquet``
- ``2_base_sector/ccass_top50_pct_reference.parquet``

输出：每股票每日一行的 panel，含原始聚合与 50 个因子列（见 FACTOR_DEFS）。

口径纪律（写进代码，不在报告里重复）：
- 参与方 = 代客席位；分类见 ``backend.shared.ccass_participants``；
- ``holding_percentage`` 是占已发行股本；已发行股本优先用当日 qty/pct 中位估计，
  缺失时用 reference 表；
- top50 截断：所有 CCASS 结构因子只反映前 50 大参与者；南向用 hsgt_south 全量；
- 所有滚动窗口只用当日及之前数据；收益因子用复权收盘（daily_backward）；
- 公司行动日由 ``ccass_top50`` 修复层标记（pct 缺失/异常），因子层不再猜。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backend.shared.ccass_participants import (
    GROUPS,
    categories,
    classify_frame,
)
from backend.shared.ccass_top50 import load_reference_issued
from backend.shared.kline_canonical import canonicalize

log = logging.getLogger(__name__)

CCASS_REL = "2_base_sector/ccass_top50"
SOUTH_REL = "2_base_sector/hsgt_south"
KLINE_REL = "1_kline_data/daily_forward"
BACKWARD_REL = "1_kline_data/daily_backward"
REFERENCE_REL = "2_base_sector/ccass_top50_pct_reference.parquet"
AH_MEMBERSHIP_REL = "2_base_sector/ah_membership.parquet"
AH_PREMIUM_REL = "2_base_sector/ah_premium"
SECTOR_REL = "2_base_sector/sector"

CATS = categories()


#: 50 个因子的定义（key, category, expected=1/-1/0 未定, signal=是否进 IC）
FACTOR_DEFS: list[dict[str, Any]] = [
    {"key": "south_flow5_amt", "cat": "A 南向", "expected": 1, "no": 1},
    {"key": "south_z60", "cat": "A 南向", "expected": 1, "no": 2},
    {"key": "south_pct_rank250", "cat": "A 南向", "expected": -1, "no": 3},
    {"key": "south_stability20", "cat": "A 南向", "expected": 1, "no": 4},
    {"key": "south_contrarian", "cat": "A 南向", "expected": 1, "no": 5},
    {"key": "south_chase_corr60", "cat": "A 南向", "expected": -1, "no": 6},
    {"key": "south_consec_inflow", "cat": "A 南向", "expected": 1, "no": 7},
    {"key": "south_industry_rel5", "cat": "A 南向", "expected": 1, "no": 8},
    {"key": "south_ah_interact", "cat": "A 南向", "expected": 1, "no": 9},
    {"key": "south_rebound", "cat": "A 南向", "expected": 1, "no": 10},
    {"key": "foreign_cust_d20", "cat": "B 外资", "expected": 1, "no": 11},
    {"key": "foreign_ib_d5", "cat": "B 外资", "expected": 0, "no": 12},
    {"key": "foreign_minus_south_d20", "cat": "B 外资", "expected": 0, "no": 13},
    {"key": "foreign_south_same_strength", "cat": "B 外资", "expected": 1, "no": 14},
    {"key": "foreign_pct_rank250", "cat": "B 外资", "expected": 0, "no": 15},
    {"key": "custodian_count_d20", "cat": "B 外资", "expected": 1, "no": 16},
    {"key": "foreign_accel", "cat": "B 外资", "expected": 1, "no": 17},
    {"key": "foreign_max_outflow20", "cat": "B 外资", "expected": -1, "no": 18},
    {"key": "internet_retail_d10", "cat": "C 散户", "expected": -1, "no": 19},
    {"key": "traditional_retail_d10", "cat": "C 散户", "expected": -1, "no": 20},
    {"key": "retail_chase", "cat": "C 散户", "expected": -1, "no": 21},
    {"key": "retail_panic", "cat": "C 散户", "expected": 1, "no": 22},
    {"key": "retail_industry_rel10", "cat": "C 散户", "expected": -1, "no": 23},
    {"key": "local_small_pct", "cat": "C 散户", "expected": -1, "no": 24},
    {"key": "retail_minus_institution_d10", "cat": "C 散户", "expected": -1, "no": 25},
    {"key": "chinese_broker_d20", "cat": "C 散户", "expected": 0, "no": 26},
    {"key": "top5_ex_south_d20", "cat": "D 集中度", "expected": 0, "no": 27},
    {"key": "conc_volume_divergence", "cat": "D 集中度", "expected": 1, "no": 28},
    {"key": "entropy_d20", "cat": "D 集中度", "expected": -1, "no": 29},
    {"key": "top1_pct_d20", "cat": "D 集中度", "expected": 0, "no": 30},
    {"key": "top1_switch_20d", "cat": "D 集中度", "expected": 0, "no": 31},
    {"key": "top10_new_entrants_20d", "cat": "D 集中度", "expected": 1, "no": 32},
    {"key": "gini_d60", "cat": "D 集中度", "expected": 0, "no": 33},
    {"key": "institutional_share", "cat": "D 集中度", "expected": 1, "no": 34},
    {"key": "participant_count_d60_rate", "cat": "D 集中度", "expected": 1, "no": 35},
    {"key": "offexchange_intensity20", "cat": "E 转仓", "expected": -1, "no": 36},
    {"key": "large_entry_count60", "cat": "E 转仓", "expected": -1, "no": 37},
    {"key": "transfer_to_minor_share20", "cat": "E 转仓", "expected": -1, "no": 38},
    {"key": "paired_transfer_count20", "cat": "E 转仓", "expected": -1, "no": 39},
    {"key": "abs_delta_over_volume20", "cat": "E 转仓", "expected": -1, "no": 40},
    {"key": "post_transfer_5d_excess", "cat": "E 转仓", "expected": -1, "no": 41,
     "signal": False},
    {"key": "pledge_proxy20", "cat": "E 转仓", "expected": -1, "no": 42},
    {"key": "post_rights_retail_share", "cat": "E 转仓", "expected": -1, "no": 43,
     "signal": False},
    {"key": "ccass_coverage", "cat": "F 流动性", "expected": -1, "no": 44},
    {"key": "ccass_coverage_d60", "cat": "F 流动性", "expected": -1, "no": 45},
    {"key": "effective_float", "cat": "F 流动性", "expected": 0, "no": 46},
    {"key": "chip_turnover20", "cat": "F 流动性", "expected": 0, "no": 47},
    {"key": "smart_money", "cat": "G 复合", "expected": 1, "no": 48},
    {"key": "smart_money_x_mom", "cat": "G 复合", "expected": 0, "no": 49},
    {"key": "smart_money_risk_adj", "cat": "G 复合", "expected": 1, "no": 50},
]

FACTOR_KEYS = [d["key"] for d in FACTOR_DEFS if d.get("signal", True)]


# ---------------------------------------------------------------- 目录/读取


def _root() -> Path:
    from backend.services.engine.data_platform.quanthk_hub import (
        _resolve_quanthk_data_dir,
    )

    return _resolve_quanthk_data_dir()


def _dates(rel: str) -> list[str]:
    root = _root() / rel
    if not root.is_dir():
        return []
    return sorted(
        p.name[3:] for p in root.glob("dt=*") if (p / "data.parquet").is_file()
    )


def _read_parquet(rel: str, dt: str, cols: list[str] | None = None) -> pd.DataFrame:
    path = _root() / rel / f"dt={dt}" / "data.parquet"
    if not path.is_file():
        return pd.DataFrame()
    return pd.read_parquet(path, columns=cols)


# ---------------------------------------------------------------- 辅助映射


def _reference_series() -> pd.Series:
    return pd.Series(load_reference_issued(_root() / REFERENCE_REL), dtype="float64")


def _sector_map() -> dict[str, str]:
    d = _root() / SECTOR_REL
    out: dict[str, str] = {}
    if d.is_dir():
        for f in d.glob("*.parquet"):
            try:
                row = pd.read_parquet(f)
            except Exception:  # noqa: BLE001
                continue
            if row.empty:
                continue
            val = str(row.iloc[0].get("industry") or row.iloc[0].get("sector") or "").strip()
            if val:
                out[str(row.iloc[0].get("symbol") or f.stem)] = val
    # Yahoo sector/industry 当前全空（实测 2,818 个文件 0 个非空）；用 akshare
    # 公司资料的「所属行业」兜底。资料是 2026-08 快照，行业视为静态。
    prof = _root() / "2_base_sector" / "akshare_profile"
    if prof.is_dir():
        for f in prof.glob("*.parquet"):
            try:
                row = pd.read_parquet(f, columns=["symbol", "所属行业"])
            except Exception:  # noqa: BLE001
                continue
            if row.empty:
                continue
            sym = str(row.iloc[0].get("symbol") or f.stem)
            ind = str(row.iloc[0].get("所属行业") or "").strip()
            if ind and sym not in out:
                out[sym] = ind
    return out


def _ah_membership() -> dict[str, str]:
    p = _root() / AH_MEMBERSHIP_REL
    if not p.is_file():
        return {}
    df = pd.read_parquet(p)
    if not {"h_symbol", "a_symbol"}.issubset(df.columns):
        return {}
    return {str(h): str(a) for h, a in zip(df.h_symbol, df.a_symbol, strict=False)}


def _ah_premium(dt: str) -> dict[str, float]:
    path = _root() / AH_PREMIUM_REL / f"dt={dt}" / "data.parquet"
    if not path.is_file():
        return {}
    try:
        df = pd.read_parquet(path, columns=["h_symbol", "premium_pct"])
    except Exception:  # noqa: BLE001
        return {}
    return {
        str(h): float(v) / 100.0
        for h, v in zip(df.h_symbol, df.premium_pct, strict=False)
        if pd.notna(v)
    }


def _read_ccass(dt: str) -> pd.DataFrame:
    df = _read_parquet(
        CCASS_REL,
        dt,
        [
            "stock_code",
            "participant_id",
            "participant_name",
            "holding_quantity",
            "holding_percentage",
        ],
    )
    if df.empty:
        return df
    df = df.copy()
    df["stock_code"] = df["stock_code"].astype(str)
    df = df[df["stock_code"].str.endswith(".HK")]
    qty = pd.to_numeric(df["holding_quantity"], errors="coerce")
    pct = pd.to_numeric(df["holding_percentage"], errors="coerce")
    df = df.loc[qty.gt(0)].copy()
    df["holding_quantity"] = qty.loc[qty.gt(0)].astype("int64")
    df["holding_percentage"] = pct.loc[qty.gt(0)]
    df = df.drop_duplicates(["stock_code", "participant_id"], keep="last")
    return classify_frame(df)


def _read_south(dt: str) -> pd.DataFrame:
    df = _read_parquet(SOUTH_REL, dt, ["symbol", "holding_quantity", "holding_percentage"])
    if df.empty:
        return df
    df = df.rename(columns={"symbol": "stock_code"}).copy()
    df["stock_code"] = df["stock_code"].astype(str)
    df = df.drop_duplicates("stock_code", keep="last")
    df["south_qty"] = pd.to_numeric(df["holding_quantity"], errors="coerce")
    df["south_pct"] = pd.to_numeric(df["holding_percentage"], errors="coerce")
    return df[["stock_code", "south_qty", "south_pct"]]


def _read_kline(dt: str) -> pd.DataFrame:
    raw = _read_parquet(KLINE_REL, dt)
    if raw.empty:
        return pd.DataFrame(columns=["stock_code", "close_raw", "volume", "amount", "close_adj"])
    # release 重叠期必须一个股票日一行；paid_hk 历史优先（见 kline_canonical）
    if {"symbol", "time"}.issubset(raw.columns):
        raw = canonicalize(raw)
    raw = raw[["symbol", "close", "volume", "amount"]]
    raw = raw.rename(columns={"symbol": "stock_code", "close": "close_raw"})
    raw = raw.drop_duplicates("stock_code", keep="last").copy()
    raw["stock_code"] = raw["stock_code"].astype(str)
    adj = _read_parquet(BACKWARD_REL, dt, ["symbol", "close"])
    if adj.empty:
        raw["close_adj"] = raw["close_raw"]
    else:
        adj = adj.rename(columns={"symbol": "stock_code", "close": "close_adj"})
        adj = adj.drop_duplicates("stock_code", keep="last")
        raw = raw.merge(adj, on="stock_code", how="left")
        raw["close_adj"] = raw["close_adj"].fillna(raw["close_raw"])
    for c in ("close_raw", "close_adj", "volume", "amount"):
        raw[c] = pd.to_numeric(raw[c], errors="coerce")
    return raw


# ---------------------------------------------------------------- 单日聚合


def _issued_shares(df: pd.DataFrame, ref: pd.Series) -> pd.Series:
    mask = df["holding_percentage"].between(0.005, 1.0) & df["holding_quantity"].gt(0)
    if mask.any():
        implied = (
            df.loc[mask, "holding_quantity"] / df.loc[mask, "holding_percentage"]
        )
        issued = implied.groupby(df.loc[mask, "stock_code"]).median()
    else:
        issued = pd.Series(dtype="float64")
    out = issued.reindex(df["stock_code"].drop_duplicates())
    out = out.combine_first(ref.reindex(out.index))
    return out.rename("issued")


def _daily_aggregates(
    dt: str,
    cur: pd.DataFrame,
    prev: pd.DataFrame | None,
    ref: pd.Series,
    sector: dict[str, str],
    ah_membership: dict[str, str],
) -> pd.DataFrame:
    """单日 CCASS + 南向 + 行情 → 每股票一行原始聚合。"""
    issued = _issued_shares(cur, ref)
    out = pd.DataFrame(index=issued.index)
    out["issued"] = issued
    out["n_pis"] = cur.groupby("stock_code").size()
    out["ccass_qty"] = cur.groupby("stock_code")["holding_quantity"].sum()
    out["ccass_pct"] = cur.groupby("stock_code")["holding_percentage"].sum(min_count=1)

    # 大类持股（占比/数量）
    for cat in CATS:
        sub = cur[cur["participant_category"] == cat]
        out[f"cat_pct_{cat}"] = sub.groupby("stock_code")["holding_percentage"].sum(
            min_count=1
        )
        out[f"cat_qty_{cat}"] = sub.groupby("stock_code")["holding_quantity"].sum()
    out[[c for c in out.columns if c.startswith("cat_pct_")]] = out[
        [c for c in out.columns if c.startswith("cat_pct_")]
    ].fillna(0.0)
    out[[c for c in out.columns if c.startswith("cat_qty_")]] = out[
        [c for c in out.columns if c.startswith("cat_qty_")]
    ].fillna(0)

    # 集中度（全部 / 剔除南向）
    def _concat(prefix: str, data: pd.DataFrame) -> None:
        data = data.sort_values(
            ["stock_code", "holding_quantity"], ascending=[True, False]
        ).copy()
        data["_rank"] = data.groupby("stock_code").cumcount() + 1
        top = (
            data.loc[data["_rank"] <= 10]
            .groupby(["stock_code", "_rank"])["holding_percentage"]
            .sum(min_count=1)
            .unstack()
        )
        top_q = (
            data.loc[data["_rank"] <= 10]
            .groupby(["stock_code", "_rank"])["holding_quantity"]
            .sum()
            .unstack()
        )
        for k in (1, 3, 5, 10):
            out[f"{prefix}top{k}_pct"] = top[k] if k in top.columns else np.nan
            out[f"{prefix}top{k}_qty"] = top_q[k] if k in top_q.columns else np.nan
        if prefix == "":
            top30 = (
                data.loc[data["_rank"] <= 30]
                .groupby("stock_code")["holding_percentage"]
                .sum(min_count=1)
            )
            out["top30_pct"] = top30
            out["outside_top30_pct"] = out["ccass_pct"] - top30
        if prefix == "":
            out["top1_id"] = (
                data.loc[data["_rank"] == 1]
                .set_index("stock_code")["participant_id"]
                .astype(str)
            )
            out["top10_ids"] = (
                data.loc[data["_rank"] <= 10]
                .groupby("stock_code")["participant_id"]
                .apply(lambda s: "|".join(map(str, s)))
            )

    _concat("", cur)
    _concat("ex_south_", cur[cur["participant_category"] != "south"])

    # HHI / 熵 / Gini（占比用披露内份额）
    pct = cur["holding_percentage"]
    total = cur.groupby("stock_code")["holding_percentage"].transform(
        lambda s: s.sum(min_count=1)
    )
    w = pct / total
    w2 = w * w
    out["hhi"] = w2.groupby(cur["stock_code"]).sum(min_count=1)
    wl = w * np.log(w.where(w > 0))
    out["entropy"] = -wl.groupby(cur["stock_code"]).sum(min_count=1) / np.log(
        out["n_pis"].clip(lower=2)
    )
    out.loc[out["n_pis"] <= 1, "entropy"] = 0.0
    valid = cur.loc[pct.notna()].copy()
    if len(valid):
        valid["_r"] = valid.groupby("stock_code")["holding_percentage"].rank(
            method="first", ascending=True
        )
        valid["_ix"] = valid["_r"] * valid["holding_percentage"]
        g = valid.groupby("stock_code").agg(
            sum_ix=("_ix", "sum"),
            sum_x=("holding_percentage", "sum"),
            n=("holding_percentage", "size"),
        )
        g = g[g["n"] > 1]
        out["gini"] = (
            2 * g["sum_ix"] / (g["n"] * g["sum_x"]) - (g["n"] + 1) / g["n"]
        )
    else:
        out["gini"] = np.nan

    # 托管行数量（外资 + 本地银行托管部，pct≥0.1%）
    cust = cur[
        cur["participant_category"].isin({"foreign_custodian", "local_custodian"})
        & (cur["holding_percentage"] >= 0.001)
    ]
    out["custodian_count"] = cust.groupby("stock_code").size().reindex(out.index).fillna(0)

    # 当日流量（与上一交易日 top50 对照）
    keys = ["stock_code", "participant_id"]
    if prev is None:
        for c in (
            "gross_abs_delta", "net_delta", "entry_qty", "exit_qty",
            "paired_event", "transfer_to_minor", "large_entry_event",
            "offexchange_daily",
        ):
            out[c] = np.nan
    else:
        m = prev[keys + ["holding_quantity"]].rename(
            columns={"holding_quantity": "qty_prev"}
        ).merge(
            cur[keys + ["holding_quantity", "participant_category"]],
            on=keys,
            how="outer",
            indicator=True,
        )
        both = m["_merge"] == "both"
        m["delta"] = np.where(both, m["holding_quantity"] - m["qty_prev"], np.nan)
        m["_cat"] = m["participant_category"].fillna("")
        cont = m.loc[both]
        gross = cont.groupby("stock_code")["delta"].apply(lambda s: s.abs().sum())
        net = cont.groupby("stock_code")["delta"].sum()
        pos = cont.loc[cont["delta"] > 0].groupby("stock_code")["delta"].sum()
        neg = cont.loc[cont["delta"] < 0].groupby("stock_code")["delta"].sum()
        entry = m.loc[m["_merge"] == "right_only"].groupby("stock_code")[
            "holding_quantity"
        ].sum()
        exit_ = m.loc[m["_merge"] == "left_only"].groupby("stock_code")["qty_prev"].sum(
            min_count=1
        )
        out["gross_abs_delta"] = gross
        out["net_delta"] = net
        out["entry_qty"] = entry
        out["exit_qty"] = exit_

        minor = set(GROUPS["minor"])
        pos_minor = (
            cont.loc[(cont["delta"] > 0) & cont["_cat"].isin(minor)]
            .groupby("stock_code")["delta"]
            .sum()
        )
        gross_ratio = gross.reindex(out.index) / out["issued"]
        minor_ratio = (pos_minor / pos.replace(0, np.nan)).reindex(out.index)
        out["transfer_to_minor"] = np.where(
            gross_ratio > 0.005, minor_ratio, np.nan
        )
        pos_s = pos.reindex(out.index).fillna(0.0)
        neg_s = neg.reindex(out.index).fillna(0.0)
        max_side = pd.concat([pos_s, -neg_s], axis=1).max(axis=1)
        out["paired_event"] = (
            (pos_s > 0)
            & (neg_s < 0)
            & ((pos_s + neg_s).abs() <= 0.1 * max_side)
            & ((pos_s - neg_s) / out["issued"] > 0.005)
        ).astype(float)

        prev_total = prev.groupby("stock_code")["holding_quantity"].sum()
        cur_total = out["ccass_qty"]
        out["large_entry_event"] = (
            ((cur_total - prev_total) / out["issued"]) > 0.02
        ).astype(float)
        out["offexchange_daily"] = np.nan  # 需成交量，待行情 join 后计算

    # 行情 / 南向 / 行业 / AH
    kline = _read_kline(dt)
    if not kline.empty:
        out = out.join(kline.set_index("stock_code"), how="left")
    else:
        for c in ("close_raw", "close_adj", "volume", "amount"):
            out[c] = np.nan
    # 场外转仓：总持股毛变动中无法被成交量解释的部分（按已发行股本归一）
    out["offexchange_daily"] = (
        (out["gross_abs_delta"] - out["volume"]).clip(lower=0)
        / out["issued"].replace(0, np.nan)
    )
    south = _read_south(dt)
    if not south.empty:
        out = out.join(south.set_index("stock_code"), how="left")
    else:
        out["south_qty"] = np.nan
        out["south_pct"] = np.nan
    out["industry"] = out.index.map(lambda s: sector.get(str(s), "UNKNOWN"))
    out["ah_symbol"] = out.index.map(lambda s: ah_membership.get(str(s)))
    ah = _ah_premium(dt)
    out["ah_premium"] = out.index.map(lambda s: ah.get(str(s)))
    out["date"] = pd.Timestamp(dt)
    out["stock_code"] = out.index
    return out.reset_index(drop=True)


# ---------------------------------------------------------------- 时间序列因子


def _shift(panel: pd.DataFrame, col: str, n: int) -> pd.Series:
    return panel.groupby("stock_code", sort=False)[col].shift(n)


def _roll(panel: pd.DataFrame, series: pd.Series, win: int, how: str = "mean") -> pd.Series:
    g = series.groupby(panel["stock_code"], sort=False)
    if how == "mean":
        return g.transform(lambda s: s.rolling(win, min_periods=max(5, win // 3)).mean())
    if how == "std":
        return g.transform(lambda s: s.rolling(win, min_periods=max(5, win // 3)).std())
    if how == "sum":
        return g.transform(lambda s: s.rolling(win, min_periods=1).sum())
    if how == "min":
        return g.transform(lambda s: s.rolling(win, min_periods=max(5, win // 3)).min())
    raise ValueError(how)


def _rank250(panel: pd.DataFrame, series: pd.Series) -> pd.Series:
    g = series.groupby(panel["stock_code"], sort=False)
    return g.transform(
        lambda s: s.rolling(250, min_periods=60).rank(pct=True)
    )


def _consecutive_positive(panel: pd.DataFrame, series: pd.Series) -> pd.Series:
    pos = series > 0
    # 每股票内按「连续同值」分组累计
    key = panel["stock_code"].astype(str) + "|" + (pos != pos.shift()).cumsum().astype(str)
    streak = pos.groupby(key, sort=False).cumsum()
    return streak.where(pos, 0).astype("float64")


def _new_entrants_20d(panel: pd.DataFrame) -> pd.Series:
    out = pd.Series(np.nan, index=panel.index, dtype="float64")
    for _, idx in panel.groupby("stock_code", sort=False).groups.items():
        vals = panel.loc[idx, "top10_ids"].fillna("").tolist()
        for i, v in enumerate(vals):
            if i < 20:
                continue
            cur = set(str(v).split("|")) if v else set()
            prev = set(str(vals[i - 20]).split("|")) if vals[i - 20] else set()
            out.loc[idx[i]] = float(len(cur - prev))
    return out


def compute_factors(panel: pd.DataFrame) -> pd.DataFrame:
    """在日频原始聚合上计算 50 个因子（全部只用 T 及之前）。"""
    p = panel.sort_values(["stock_code", "date"]).reset_index(drop=True)
    for col in ("close_raw", "close_adj", "amount", "volume", "issued"):
        p[col] = pd.to_numeric(p[col], errors="coerce")
    # 收益
    for n in (1, 5, 20, 60):
        p[f"ret{n}"] = p.groupby("stock_code", sort=False)["close_adj"].transform(
            lambda s, n=n: s / s.shift(n) - 1.0
        )
    p["mcap"] = p["close_raw"] * p["issued"]
    p["amount20"] = _roll(p, p["amount"], 20)
    p["turnover20"] = p["amount20"] / p["mcap"].replace(0, np.nan)

    # ---------------- A 南向 ----------------
    p["south_d1"] = p["south_pct"] - _shift(p, "south_pct", 1)
    p["south_d5"] = p["south_pct"] - _shift(p, "south_pct", 5)
    p["south_d10"] = p["south_pct"] - _shift(p, "south_pct", 10)
    p["south_d20"] = p["south_pct"] - _shift(p, "south_pct", 20)
    p["south_d60"] = p["south_pct"] - _shift(p, "south_pct", 60)
    flow5 = (
        (p["south_qty"] - _shift(p, "south_qty", 5)) * p["close_raw"]
    )
    p["south_flow5_amt"] = flow5 / _roll(p, p["amount"], 5).replace(0, np.nan)
    base = _shift(p, "south_pct", 1)
    mean60 = _roll(p, base, 60)
    std60 = _roll(p, base, 60, "std")
    p["south_z60"] = (p["south_pct"] - mean60) / std60.replace(0, np.nan)
    p["south_pct_rank250"] = _rank250(p, base)
    p["south_stability20"] = _roll(p, p["south_d1"], 20) / _roll(
        p, p["south_d1"], 20, "std"
    ).replace(0, np.nan)
    p["south_contrarian"] = np.where(
        (p["ret5"] < 0) & (p["south_d5"] > 0), -p["ret5"] * p["south_d5"], 0.0
    )
    p["south_chase_corr60"] = p.groupby("stock_code", sort=False).apply(
        lambda g: g["south_d20"].rolling(60, min_periods=20).corr(g["ret20"]),
        include_groups=False,
    ).reset_index(level=0, drop=True).reindex(p.index)
    p["south_consec_inflow"] = _consecutive_positive(p, p["south_d1"])
    p["south_industry_rel5"] = p["south_d5"] - p.groupby(
        ["date", "industry"], sort=False
    )["south_d5"].transform("mean")
    p["south_ah_interact"] = np.where(
        p["ah_premium"].notna(), p["south_d5"] * p["ah_premium"], np.nan
    )
    p["south_rebound"] = np.where(
        (p["south_d20"] < 0) & (p["south_d5"] > 0),
        p["south_d5"] - p["south_d20"],
        0.0,
    )

    # ---------------- B 外资 ----------------
    fc = p["cat_pct_foreign_custodian"]
    p["foreign_cust_d5"] = fc - _shift(p, "cat_pct_foreign_custodian", 5)
    p["foreign_cust_d20"] = fc - _shift(p, "cat_pct_foreign_custodian", 20)
    p["foreign_cust_d10"] = fc - _shift(p, "cat_pct_foreign_custodian", 10)
    p["foreign_ib_d5"] = p["cat_pct_foreign_ib"] - _shift(
        p, "cat_pct_foreign_ib", 5
    )
    p["foreign_minus_south_d20"] = p["foreign_cust_d20"] - p["south_d20"]
    p["foreign_south_same_strength"] = np.where(
        np.sign(p["foreign_cust_d20"]) == np.sign(p["south_d20"]),
        np.minimum(p["foreign_cust_d20"].abs(), p["south_d20"].abs()),
        0.0,
    )
    p["foreign_pct_rank250"] = _rank250(p, _shift(p, "cat_pct_foreign_custodian", 1))
    p["custodian_count_d20"] = p["custodian_count"] - _shift(p, "custodian_count", 20)
    p["foreign_accel"] = p["foreign_cust_d5"] - p["foreign_cust_d20"] / 4.0
    p["foreign_daily_chg"] = p["cat_pct_foreign_custodian"] - _shift(
        p, "cat_pct_foreign_custodian", 1
    )
    p["foreign_max_outflow20"] = (-_roll(p, p["foreign_daily_chg"], 20, "min")).clip(
        lower=0
    )

    # ---------------- C 散户 ----------------
    ir = p["cat_pct_internet_retail"]
    tr = p["cat_pct_traditional_retail"]
    p["internet_retail_d10"] = ir - _shift(p, "cat_pct_internet_retail", 10)
    p["traditional_retail_d10"] = tr - _shift(p, "cat_pct_traditional_retail", 10)
    retail_d5 = (ir + tr) - _shift(p, "cat_pct_internet_retail", 5) - _shift(
        p, "cat_pct_traditional_retail", 5
    )
    p["retail_d5"] = retail_d5
    p["retail_d10"] = (ir + tr) - _shift(p, "cat_pct_internet_retail", 10) - _shift(
        p, "cat_pct_traditional_retail", 10
    )
    p["retail_chase"] = np.where(
        (p["ret5"] > 0) & (retail_d5 > 0), retail_d5 * p["ret5"], 0.0
    )
    p["retail_panic"] = np.where(
        (p["ret5"] < 0) & (retail_d5 < 0), (-p["ret5"]) * (-retail_d5), 0.0
    )
    p["retail_industry_rel10"] = p["retail_d10"] - p.groupby(
        ["date", "industry"], sort=False
    )["retail_d10"].transform("mean")
    p["local_small_category_pct"] = (
        p["cat_pct_local_small_broker"]
        + p["cat_pct_shell_related"]
        + p["cat_pct_finance_company"]
    )
    # 因子 24 的严格口径：剔除前 30 大参与者后的其余参与者合计占比
    p["local_small_pct"] = p["outside_top30_pct"]
    p["retail_minus_institution_d10"] = p["retail_d10"] - (
        p["cat_pct_foreign_custodian"]
        - _shift(p, "cat_pct_foreign_custodian", 10)
        + p["south_d10"]
    )
    p["chinese_broker_d20"] = p["cat_pct_chinese_broker"] - _shift(
        p, "cat_pct_chinese_broker", 20
    )

    # ---------------- D 集中度 ----------------
    p["top5_ex_south_d20"] = p["ex_south_top5_pct"] - _shift(p, "ex_south_top5_pct", 20)
    p["turnover20_d20"] = p["turnover20"] - _shift(p, "turnover20", 20)
    p["conc_volume_divergence"] = np.where(
        (p["top5_ex_south_d20"] > 0) & (p["turnover20_d20"] < 0),
        p["top5_ex_south_d20"] * (-p["turnover20_d20"]),
        0.0,
    )
    p["entropy_d20"] = p["entropy"] - _shift(p, "entropy", 20)
    p["top1_pct_d20"] = p["top1_pct"] - _shift(p, "top1_pct", 20)
    prev_top1 = _shift(p, "top1_id", 20)
    p["top1_switch_20d"] = (
        prev_top1.notna() & p["top1_id"].notna() & (p["top1_id"] != prev_top1)
    ).astype(float)
    p["top10_new_entrants_20d"] = _new_entrants_20d(p)
    p["gini_d60"] = p["gini"] - _shift(p, "gini", 60)
    p["institutional_share"] = (
        (
            p["cat_qty_foreign_custodian"]
            + p["cat_qty_local_custodian"]
            + p["south_qty"].fillna(0)
        )
        / p["ccass_qty"].replace(0, np.nan)
    ).clip(upper=1.0)
    prev_n = _shift(p, "n_pis", 60)
    p["participant_count_d60_rate"] = (p["n_pis"] - prev_n) / prev_n.replace(0, np.nan)

    # ---------------- E 转仓 ----------------
    p["offexchange_intensity20"] = _roll(p, p["offexchange_daily"], 20, "sum")
    p["large_entry_count60"] = _roll(p, p["large_entry_event"], 60, "sum")
    p["transfer_to_minor_share20"] = _roll(p, p["transfer_to_minor"], 20)
    p["paired_transfer_count20"] = _roll(p, p["paired_event"], 20, "sum")
    p["abs_delta_over_volume20"] = _roll(
        p, p["gross_abs_delta"] / p["volume"].replace(0, np.nan), 20
    )
    p["pledge_proxy20"] = (
        p["cat_pct_finance_company"] + p["cat_pct_shell_related"]
    ) - (
        _shift(p, "cat_pct_finance_company", 20)
        + _shift(p, "cat_pct_shell_related", 20)
    )
    # 41/43 是事件诊断，不进入信号 IC（回测模块单独统计）
    p["post_transfer_5d_excess"] = np.nan
    p["post_rights_retail_share"] = np.nan

    # ---------------- F 流动性 ----------------
    p["ccass_coverage"] = p["ccass_pct"]
    p["ccass_coverage_d60"] = p["ccass_pct"] - _shift(p, "ccass_pct", 60)
    p["effective_float"] = (
        p["ccass_qty"] - p["top3_qty"]
    ) / p["issued"].replace(0, np.nan)
    p["chip_turnover20"] = _roll(
        p, p["gross_abs_delta"] / p["ccass_qty"].replace(0, np.nan), 20
    )

    # ---------------- G 复合 ----------------
    z = {}
    for src in ("south_d20", "foreign_cust_d20", "retail_d10"):
        z[src] = p.groupby("date", sort=False)[src].transform(
            lambda s: (s - s.mean()) / s.std(ddof=0)
        )
    p["smart_money"] = z["south_d20"] + z["foreign_cust_d20"] - z["retail_d10"]
    p["smart_money_x_mom"] = p["smart_money"] * np.sign(p["ret60"].fillna(0))
    off_q90 = p.groupby("date", sort=False)["offexchange_intensity20"].transform(
        lambda s: s.quantile(0.9)
    )
    risk_flag = (
        (p["offexchange_intensity20"] > off_q90)
        | (p["large_entry_count60"].fillna(0) >= 3)
        | (p["paired_transfer_count20"].fillna(0) >= 2)
    )
    p["smart_money_risk_adj"] = p["smart_money"].where(~risk_flag)
    return p


# ---------------------------------------------------------------- 入口


def build_panel(
    start: str | None = None,
    end: str | None = None,
    limit: int = 0,
    progress: bool = True,
) -> pd.DataFrame:
    dates = [
        d for d in _dates(CCASS_REL)
        if (start is None or d >= start) and (end is None or d <= end)
    ]
    if limit > 0:
        dates = dates[-limit:]
    ref = _reference_series()
    sector = _sector_map()
    ah = _ah_membership()
    prev = None
    rows: list[pd.DataFrame] = []
    for i, dt in enumerate(dates, 1):
        cur = _read_ccass(dt)
        if cur.empty:
            continue
        day = _daily_aggregates(dt, cur, prev, ref, sector, ah)
        rows.append(day)
        prev = cur[["stock_code", "participant_id", "holding_quantity"]].copy()
        if progress and (i % 25 == 0 or i == len(dates)):
            log.info("因子面板 %d/%d（%s）", i, len(dates), dt)
    if not rows:
        return pd.DataFrame()
    panel = pd.concat(rows, ignore_index=True)
    panel = compute_factors(panel)
    return panel
