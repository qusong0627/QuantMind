"""PIT 股票宇宙（P1）：历史每日 universe / 退市股 / 流动性。

数据源（QuantDB 本地 parquet）：
- 1_kline_data/daily_forward           正在交易的股票
- 1_kline_data/daily_forward_delisted  已退市/退出主表的股票（2016 起）
- 2_base_sector/instrument_detail      上市日 J_start / 行业
- 5_technical_derived/trade_mask       开盘涨停/停牌等不可买
- factor_research/st_pit_cache         PIT ST

产物：``pit_universe.parquet`` 一行 = (symbol, dt)，含
``in_all_a`` / ``in_liquid_a`` / ``tradable`` / ``is_new`` / ``is_st`` /
``blocked_long`` / ``amount20`` / ``delisted``。训练与严格评估只读这张表，
不各自重新推断 universe。
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

logger = logging.getLogger(__name__)

DEFAULT_LIQUID_AMOUNT20 = 5_000.0  # 万元（daily_forward.amount 单位）
DEFAULT_NEW_LISTING_DAYS = 120


def _glob(root: Path, sub: str) -> str:
    p = root / "1_kline_data" / sub
    return str(p / "dt=*" / "data.parquet")


def build_pit_universe(
    quantdb_dir: str | Path,
    out_dir: str | Path | None = None,
    *,
    liquid_amount20: float = DEFAULT_LIQUID_AMOUNT20,
    new_listing_days: int = DEFAULT_NEW_LISTING_DAYS,
) -> dict[str, Any]:
    """构建并落盘 PIT universe；返回审计摘要。"""
    root = Path(quantdb_dir)
    out_root = Path(out_dir) if out_dir else root / "5_technical_derived" / "pit_universe"
    out_root.mkdir(parents=True, exist_ok=True)
    out_file = out_root / "pit_universe.parquet"
    audit_file = out_root / "pit_universe_audit.json"

    main_glob = _glob(root, "daily_forward")
    delist_glob = _glob(root, "daily_forward_delisted")
    detail_file = root / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
    mask_file = root / "5_technical_derived" / "trade_mask" / "trade_mask.parquet"
    st_glob = str(root / "factor_research" / "st_pit_cache" / "*.parquet")

    con = duckdb.connect()
    try:
        con.execute("PRAGMA threads=8")
        con.execute("PRAGMA memory_limit='12GB'")
        con.execute(
            """
            CREATE TEMP TABLE px AS
            SELECT symbol,
                   coalesce(try_cast(time AS DATE), try_cast(strptime(CAST(time AS VARCHAR), '%Y%m%d') AS DATE)) AS dt,
                   close, volume, amount FROM read_parquet(?)
            UNION ALL
            SELECT symbol,
                   coalesce(try_cast(time AS DATE), try_cast(strptime(CAST(time AS VARCHAR), '%Y%m%d') AS DATE)) AS dt,
                   close, volume, amount FROM read_parquet(?)
            """,
            [main_glob, delist_glob],
        )
        # 同一 symbol/date 去重（主表与退市表可能重叠）
        con.execute(
            """
            CREATE TEMP TABLE px1 AS
            SELECT symbol, dt, any_value(close) AS close,
                   sum(volume) AS volume, sum(amount) AS amount
            FROM px GROUP BY symbol, dt
            """
        )
        con.execute(
            """
            CREATE TEMP TABLE detail AS
            SELECT Symbol AS symbol,
                   try_strptime(CAST(J_start AS VARCHAR), '%Y%m%d') AS j_start
            FROM read_parquet(?)
            """,
            [str(detail_file)],
        )
        con.execute(
            "CREATE TEMP TABLE delisted_symbols AS SELECT DISTINCT symbol FROM read_parquet(?)",
            [delist_glob],
        )
        # ST 缓存是每票一个文件；空文件也允许
        con.execute(
            """
            CREATE TEMP TABLE st AS
            SELECT symbol,
                   coalesce(try_cast(time AS DATE), try_cast(strptime(CAST(time AS VARCHAR), '%Y%m%d') AS DATE)) AS dt,
                   TRUE AS is_st
            FROM read_parquet(?, union_by_name=true)
            WHERE coalesce(try_cast(is_st AS BOOLEAN), FALSE)
            """,
            [st_glob],
        )
        con.execute(
            """
            CREATE TEMP TABLE mask AS
            SELECT symbol, CAST(dt AS INTEGER) AS dt_int, coalesce(blocked_long, FALSE) AS blocked_long
            FROM read_parquet(?)
            """,
            [str(mask_file)],
        )
        _unadj_globs = [
            _glob(root, "daily_unadjusted"),
            _glob(root, "daily_unadjusted_delisted"),
        ]
        _unadj_globs = [g for g in _unadj_globs if glob.glob(g)]
        if _unadj_globs:
            con.execute(
                """
                CREATE TEMP TABLE unadj AS
                SELECT symbol, dt, any_value(close_raw) AS close_raw
                FROM (
                    SELECT symbol, CAST(time AS DATE) AS dt, close AS close_raw
                    FROM read_parquet(?)
                    UNION ALL
                    SELECT symbol, CAST(time AS DATE) AS dt, close AS close_raw
                    FROM read_parquet(?)
                ) GROUP BY symbol, dt
                """,
                [_unadj_globs[0], _unadj_globs[1] if len(_unadj_globs) > 1 else _unadj_globs[0]],
            )
        else:
            con.execute("CREATE TEMP TABLE unadj (symbol VARCHAR, dt DATE, close_raw DOUBLE)")
        con.execute(
            """
            CREATE TEMP TABLE base AS
            SELECT p.symbol, p.dt, p.close, p.volume, p.amount,
                   coalesce(d.j_start, min(p.dt) OVER (PARTITION BY p.symbol)) AS j_start,
                   (ds.symbol IS NOT NULL) AS delisted,
                   coalesce(m.blocked_long, FALSE) AS blocked_long,
                   coalesce(s.is_st, FALSE) AS is_st,
                   u.close_raw AS close_raw
            FROM px1 p
            LEFT JOIN detail d ON p.symbol = d.symbol
            LEFT JOIN delisted_symbols ds ON p.symbol = ds.symbol
            LEFT JOIN mask m ON p.symbol = m.symbol AND CAST(strftime(p.dt, '%Y%m%d') AS INTEGER) = m.dt_int
            LEFT JOIN st s ON p.symbol = s.symbol AND p.dt = s.dt
            LEFT JOIN unadj u ON p.symbol = u.symbol AND p.dt = u.dt
            """
        )
        con.execute(
            f"""
            CREATE TEMP TABLE enriched AS
            SELECT *,
                   avg(amount) OVER (PARTITION BY symbol ORDER BY dt ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS amount20,
                   (dt < j_start + INTERVAL {int(new_listing_days)} DAY) AS is_new
            FROM base
            """
        )
        con.execute(
            f"""
            CREATE TEMP TABLE final AS
            SELECT
                symbol,
                dt AS trade_date,
                close,
                close_raw,
                volume,
                amount,
                amount20,
                is_new,
                is_st,
                blocked_long,
                delisted,
                (volume > 0 AND NOT blocked_long AND NOT is_st) AS tradable,
                TRUE AS in_all_a,
                (volume > 0 AND amount20 >= {float(liquid_amount20)}
                 AND NOT is_st AND NOT is_new) AS in_liquid_a
            FROM enriched
            WHERE dt >= j_start
            """
        )
        con.execute(
            f"COPY (SELECT * FROM final ORDER BY trade_date, symbol) TO '{out_file}' "
            "WITH (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        summary = con.execute(
            """
            SELECT count(*) AS rows, count(DISTINCT symbol) AS symbols,
                   min(trade_date) AS min_date, max(trade_date) AS max_date,
                   sum(CASE WHEN delisted THEN 1 ELSE 0 END) AS delisted_rows,
                   sum(CASE WHEN is_new THEN 1 ELSE 0 END) AS new_rows,
                   sum(CASE WHEN tradable THEN 1 ELSE 0 END) AS tradable_rows,
                   sum(CASE WHEN in_liquid_a THEN 1 ELSE 0 END) AS liquid_rows
            FROM final
            """
        ).fetchone()
        yearly = con.execute(
            "SELECT year(trade_date) AS y, count(*) AS rows, count(DISTINCT symbol) AS symbols "
            "FROM final GROUP BY 1 ORDER BY 1"
        ).fetchall()
        delisted_symbols = con.execute(
            "SELECT count(DISTINCT symbol) FROM final WHERE delisted"
        ).fetchone()[0]
    finally:
        con.close()

    sha = hashlib.sha256()
    with open(out_file, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            sha.update(chunk)
    audit = {
        "path": str(out_file),
        "sha256": sha.hexdigest(),
        "rows": int(summary[0]),
        "symbols": int(summary[1]),
        "min_date": str(summary[2]),
        "max_date": str(summary[3]),
        "delisted_rows": int(summary[4]),
        "delisted_symbols": int(delisted_symbols),
        "new_rows": int(summary[5]),
        "tradable_rows": int(summary[6]),
        "liquid_rows": int(summary[7]),
        "liquid_amount20_wan": float(liquid_amount20),
        "new_listing_days": int(new_listing_days),
        "yearly": [
            {"year": int(y), "rows": int(r), "symbols": int(s)} for y, r, s in yearly
        ],
    }
    audit_file.write_text(json.dumps(audit, ensure_ascii=False, indent=2))
    logger.info("PIT universe built: %s (%d rows, %d symbols)", out_file, audit["rows"], audit["symbols"])
    return audit


def load_pit_universe(
    path: str | Path,
    *,
    start: str | None = None,
    end: str | None = None,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """按日期范围读取 PIT universe（训练/评估共用）。"""
    import duckdb

    cols = ", ".join(columns) if columns else "*"
    where = []
    params: list[Any] = []
    if start:
        where.append("trade_date >= CAST(? AS DATE)")
        params.append(str(start)[:10])
    if end:
        where.append("trade_date <= CAST(? AS DATE)")
        params.append(str(end)[:10])
    sql = f"SELECT {cols} FROM read_parquet(?)"
    if where:
        sql += " WHERE " + " AND ".join(where)
    with duckdb.connect() as con:
        return con.execute(sql, [str(path), *params]).df()


def apply_pit_universe(
    frame: pd.DataFrame,
    universe: pd.DataFrame,
    *,
    mode: str = "all_a",
    date_col: str = "trade_date",
    symbol_col: str = "symbol",
) -> pd.DataFrame:
    """按 PIT universe 过滤训练帧；symbol 自动转后缀式。"""
    if frame.empty:
        return frame
    flag = "in_liquid_a" if str(mode).lower() in ("liquid", "liquid_a") else "in_all_a"
    u = universe[[c for c in ("symbol", "trade_date", flag) if c in universe.columns]].copy()
    if flag not in u.columns:
        raise ValueError(f"PIT universe missing flag: {flag}")

    def _suffix(raw: Any) -> str:
        s = str(raw).strip()
        if "." in s:
            return s
        if len(s) > 2 and s[:2] in ("SH", "SZ", "BJ"):
            return f"{s[2:]}.{s[:2]}"
        return s

    # 只对「键」做 left-join，再把布尔掩码套回原帧。
    # 旧实现 out.copy() + 全宽帧 merge：189 特征 × 8M 行时会同时驻留
    # 原帧/拷贝/merge 三份 190+ 列，直接打爆训练容器（2026-12-06 实测
    # 53GiB 上限 OOMKilled=true）。键列 merge 只有 2 列，峰值内存从
    # O(列数×行数) 降为 O(行数)，行为与旧实现逐行一致（PIT 键唯一）。
    u["__pit_symbol"] = u["symbol"].map(_suffix)
    u["__pit_date"] = pd.to_datetime(u["trade_date"]).dt.normalize()
    keep = u.loc[u[flag].fillna(False).to_numpy(), ["__pit_symbol", "__pit_date"]]
    keep = keep.drop_duplicates()

    frame_keys = pd.DataFrame(
        {
            "__pit_symbol": frame[symbol_col].map(_suffix).to_numpy(),
            "__pit_date": pd.to_datetime(frame[date_col]).dt.normalize().to_numpy(),
        }
    )
    matched = frame_keys.merge(
        keep, on=["__pit_symbol", "__pit_date"], how="left", indicator=True
    )
    mask = matched["_merge"].to_numpy() == "both"
    del matched, frame_keys, keep, u
    return frame.loc[mask].reset_index(drop=True)


def industry_pit_status(quantdb_dir: str | Path | None) -> dict[str, Any]:
    """行业 PIT 就绪状态（只读 audit；缺失/不足 95% 一律 ready=False）。"""
    root = Path(quantdb_dir) if quantdb_dir else Path("/data/quantdb")
    audit_path = root / "2_base_sector" / "industry_pit" / "industry_pit_audit.json"
    if not audit_path.is_file():
        return {"available": False, "ready": False, "coverage_pct": None,
                "reason": "industry_pit_audit_missing"}
    try:
        data = json.loads(audit_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "ready": False, "coverage_pct": None,
                "reason": f"audit_unreadable: {exc}"}
    coverage = data.get("coverage_pct")
    ready = bool(data.get("ready_for_training")) and coverage is not None and float(coverage) >= 95.0
    return {
        "available": True,
        "ready": ready,
        "coverage_pct": coverage,
        "rows": data.get("rows"),
        "missing_rows": data.get("missing_rows"),
        "min_date": data.get("min_date"),
        "max_date": data.get("max_date"),
        "reason": None if ready else f"industry_pit_coverage_below_95: {coverage}%",
    }
