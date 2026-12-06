"""训练样本权重（WP3）：可交易 mask / ST PIT / 时间衰减。

设计要点：
- 截面 rank 标签仍在**全市场**计算，本模块只给样本加权（不可交易 → 0），
  不改变目标分布；
- 可交易判定复用 `trade_mask.parquet`（与回测/严格评估同一份），
  ST 用 PIT 缓存（`st_pit_cache`），缺文件即 fail-closed；
- 时间衰减只作用于 train（val 不做衰减，避免「未来样本权重 >1」）。
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_PREFIXES = ("SH", "SZ", "BJ")


def to_suffix(symbols: pd.Series) -> pd.Series:
    s = symbols.astype(str).str.upper()
    is_prefixed = s.str.len().gt(2) & s.str[:2].isin(_PREFIXES)
    return pd.Series(np.where(is_prefixed, s.str[2:] + "." + s.str[:2], s), index=s.index)


def _key(symbols: pd.Series, dates: pd.Series) -> pd.Series:
    return to_suffix(symbols) + "|" + pd.to_datetime(dates).dt.strftime("%Y%m%d")


def build_weights(
    frame: pd.DataFrame,
    *,
    quantdb_dir: str | Path | None,
    config: dict | None,
    market: str = "CN",
    with_decay: bool = True,
) -> np.ndarray:
    """返回与 frame 行对齐的 float32 权重（1.0 默认，0.0 不可交易）。"""
    n = len(frame)
    weights = np.ones(n, dtype=np.float32)
    cfg = config or {}
    if n == 0:
        return weights

    tradeable = bool(cfg.get("tradeable_mask"))
    exclude_st = bool(cfg.get("st"))
    new_listing_days = max(0, int(float(cfg.get("new_listing_days") or 0)))
    if tradeable or exclude_st or new_listing_days > 0:
        if market.upper() != "CN":
            raise RuntimeError(
                "sample_weight.tradeable_mask/st/new_listing_days 仅支持 CN"
                f"（当前 market={market}）"
            )
        root = Path(quantdb_dir or "")
        if not str(root) or not root.exists():
            raise RuntimeError(f"sample_weight 需要 quantdb_dir，当前为 {quantdb_dir!r}")
        keys = _key(frame["symbol"], frame["trade_date"])
    else:
        root = None
        keys = None

    if tradeable:
        mask_path = root / "5_technical_derived" / "trade_mask" / "trade_mask.parquet"
        if not mask_path.exists():
            raise RuntimeError(f"trade_mask.parquet 不存在：{mask_path}")
        mask = pd.read_parquet(mask_path)
        entry_col = "blocked_long_open" if "blocked_long_open" in mask.columns else "blocked_long"
        blocked = {
            f"{sym}|{day}"
            for day, sym in zip(
                mask.loc[mask[entry_col].astype(bool), "dt"].astype(str),
                mask.loc[mask[entry_col].astype(bool), "symbol"].astype(str),
                strict=True,
            )
        }
        if blocked:
            hit = keys.isin(blocked).to_numpy()
            weights[hit] = 0.0
            logger.info(
                "sample_weight: tradeable_mask zeroed %d/%d rows (%.2f%%)",
                int(hit.sum()), n, 100.0 * hit.sum() / max(1, n),
            )

    if exclude_st:
        cache = root / "factor_research" / "st_pit_cache"
        if not cache.exists():
            raise RuntimeError(f"st_pit_cache 不存在：{cache}")
        suffixes = pd.unique(to_suffix(frame["symbol"]))
        st_keys: set[str] = set()
        for sym in suffixes:
            path = cache / f"{sym}.parquet"
            if not path.exists():
                continue
            try:
                cached = pd.read_parquet(path, columns=["time", "is_st"])
            except Exception as exc:  # noqa: BLE001 — 单票缓存损坏不阻断全市场
                logger.warning("sample_weight: st cache unreadable %s: %s", sym, exc)
                continue
            for day in pd.to_datetime(
                cached.loc[cached["is_st"], "time"], errors="coerce"
            ).dt.strftime("%Y%m%d").dropna():
                st_keys.add(f"{sym}|{day}")
        if st_keys:
            hit = keys.isin(st_keys).to_numpy()
            weights[hit] = 0.0
            logger.info(
                "sample_weight: ST zeroed %d/%d rows (%.2f%%)",
                int(hit.sum()), n, 100.0 * hit.sum() / max(1, n),
            )

    if new_listing_days > 0:
        detail_path = (
            root / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
        )
        if not detail_path.exists():
            raise RuntimeError(f"instrument_detail.parquet 不存在：{detail_path}")
        detail = pd.read_parquet(detail_path, columns=["Symbol", "J_start"])
        detail["Symbol"] = detail["Symbol"].astype(str)
        jstart = pd.to_datetime(
            detail["J_start"].astype(str), format="%Y%m%d", errors="coerce"
        )
        jmap = dict(zip(detail["Symbol"], jstart, strict=True))
        symbols = to_suffix(frame["symbol"])
        dates = pd.to_datetime(frame["trade_date"])
        age = (dates - symbols.map(jmap)).dt.days
        hit = (age.notna() & (age < new_listing_days)).to_numpy()
        weights[hit] = 0.0
        logger.info(
            "sample_weight: new_listing_days=%d zeroed %d/%d rows (%.2f%%)",
            new_listing_days, int(hit.sum()), n, 100.0 * hit.sum() / max(1, n),
        )

    # P2.3：容量/参与率 + 手数。capital_per_name / ADV20 > max_participation
    # 或一手（min_lot）都买不起 → 权重置 0。
    if bool(cfg.get("capacity")):
        import duckdb

        if market.upper() != "CN":
            raise RuntimeError("sample_weight.capacity 仅支持 CN")
        capital = float(cfg.get("capital_per_name") or 50_000.0)
        max_participation = float(cfg.get("max_participation") or 0.10)
        min_lot = max(1, int(float(cfg.get("min_lot") or 100)))
        if capital <= 0 or max_participation <= 0:
            raise RuntimeError("sample_weight.capacity 参数必须为正")
        if root is None:
            root = Path(quantdb_dir or "")
        pit = root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet"
        if not pit.is_file():
            raise RuntimeError(f"PIT universe 不存在，无法做容量权重：{pit}")
        syms = sorted(set(to_suffix(frame["symbol"]).astype(str)))
        lo = pd.to_datetime(frame["trade_date"]).min().strftime("%Y-%m-%d")
        hi = pd.to_datetime(frame["trade_date"]).max().strftime("%Y-%m-%d")
        with duckdb.connect() as con:
            _cols = {r[0] for r in con.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [str(pit)]
            ).fetchall()}
            _raw = ", close_raw" if "close_raw" in _cols else ", NULL AS close_raw"
            uni = con.execute(
                "SELECT symbol, CAST(trade_date AS DATE) AS d, amount20" + _raw + " "
                "FROM read_parquet(?) WHERE trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE) "
                "AND symbol IN (SELECT unnest(?))",
                [str(pit), lo, hi, syms],
            ).df()
        uni["_k"] = uni["symbol"].astype(str) + "|" + pd.to_datetime(uni["d"]).dt.strftime("%Y%m%d")
        amount_map = dict(zip(uni["_k"], uni["amount20"], strict=True))
        raw_close_map = dict(zip(uni["_k"], uni["close_raw"], strict=True))
        keys_cap = _key(frame["symbol"], frame["trade_date"]).to_numpy()
        amounts = np.array([amount_map.get(k, np.nan) for k in keys_cap], dtype=np.float64)
        close = (
            frame["close"].to_numpy(dtype=np.float64)
            if "close" in frame.columns
            else np.full(n, np.nan)
        )
        raw_close = pd.to_numeric(
            pd.Series([raw_close_map.get(k) for k in keys_cap]), errors="coerce"
        ).to_numpy(dtype=np.float64)
        # 手数用未复权真实价格；缺失时回退 qfq close
        lot_price = np.where(np.isfinite(raw_close) & (raw_close > 0), raw_close, close)
        # amount20 单位万元；一手市值 = close * min_lot 元
        participation = capital / (amounts * 1e4)
        bad = (~np.isfinite(participation)) | (participation > max_participation)
        bad |= (~np.isfinite(lot_price)) | (lot_price * min_lot > capital)
        weights[bad] = 0.0
        logger.info(
            "sample_weight: capacity zeroed %d/%d rows (missing/over participation or <1 lot)",
            int(bad.sum()), n,
        )

    # 按交易日等权：每个交易日总权重相同，避免后期股票多的日期主导（仅 train）。
    if with_decay and bool(cfg.get("date_equal")) and "trade_date" in frame.columns:
        dates = pd.to_datetime(frame["trade_date"])
        s = pd.Series(weights.astype(np.float64), index=frame.index)
        sums = s.groupby(dates).transform("sum").to_numpy()
        mean_total = len(frame) / max(1, int(dates.nunique()))
        weights = np.where(
            sums > 0, weights.astype(np.float64) * (mean_total / sums), 0.0
        ).astype(np.float32)
        logger.info(
            "sample_weight: date_equal normalized %d dates", int(dates.nunique())
        )

    # 时间衰减（仅 train；在等权之后应用，保留日期层面的近期偏好）。
    half_life = float(cfg.get("time_decay_half_life_days") or 0)
    if with_decay and half_life > 0 and "trade_date" in frame.columns:
        dates = pd.to_datetime(frame["trade_date"])
        age_days = (dates.max() - dates).dt.days.to_numpy(dtype=float)
        weights *= np.power(0.5, age_days / half_life).astype(np.float32)

    return weights


def summarize_weights(weights: np.ndarray, frame: pd.DataFrame) -> dict:
    """训练/验证集权重审计（行数、零权重比例、均值、交易日数）。"""
    w = np.asarray(weights, dtype=np.float64)
    out = {
        "rows": int(len(w)),
        "zero_rows": int((w == 0).sum()),
        "zero_pct": round(100.0 * float((w == 0).mean()), 3) if len(w) else 0.0,
        "mean": round(float(w.mean()), 6) if len(w) else 0.0,
    }
    if "trade_date" in frame.columns and len(frame):
        out["date_count"] = int(pd.to_datetime(frame["trade_date"]).nunique())
    return out

