"""严格评估器：净 Top-N + 可成交 + 成本 + 容量 + 显著性（WP2）。

口径（与 2026-11-09 训练管线规划一致）：
- 信号日 t 收盘出分；买入 t+1 开盘（默认，可切 close 做研究对照）；卖出 t+1+H 收盘。
- 可成交：ST（名称 + PIT 缓存）、停牌/无价、涨停买不进（trade_mask.blocked_long）。
- 成本：按批次均值扣 round-trip 成本，三档 15/25/40bp 同时输出。
- 组合：固定 H 交易日批次（非重叠），每档 Top-N 等权、每只固定名义本金。
- 指标：净收益、MDD、月度、换手/留存、超额（HS300/ZZ1000）、HAC t、
  block bootstrap 95% CI、PSR、参与率（容量）。

设计约束：
- 纯函数（schedule/select/metrics）可单测；数据加载集中在 `StrictEvalData`。
- 不依赖训练容器：在应用容器 / Celery worker 里跑，读 /data 下的 parquet。
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterable
from typing import Any

import numpy as np
import pandas as pd

DATA_ROOT = Path(os.getenv("QM_DATA_ROOT", "/data"))
QDB = DATA_ROOT / "quantdb"
KLINE = QDB / "1_kline_data" / "daily_forward"
DELISTED_KLINE = QDB / "1_kline_data" / "daily_forward_delisted"
INDEX = QDB / "1_kline_data" / "index_daily"
TRADE_MASK = QDB / "5_technical_derived" / "trade_mask" / "trade_mask.parquet"
ST_CACHE = QDB / "factor_research" / "st_pit_cache"
SNAPSHOT = QDB / "factor_research" / "stock_snapshot.parquet"

DEFAULT_HORIZON = 10
DEFAULT_EXIT_MAX_DELAY = 10
DEFAULT_TOP_NS = (20, 50, 100, 200, 500)
DEFAULT_COST_BPS = (15.0, 25.0, 40.0)
TRADING_DAYS = 242


# ─────────────────────────────────────────────────────────────── pure helpers


def to_suffix(symbols: Iterable[str]) -> list[str]:
    """前缀式 SH600000 → 后缀式 600000.SH（已是后缀的原样返回）。"""
    out: list[str] = []
    for raw in symbols:
        s = str(raw).strip()
        if "." in s:
            out.append(s)
        elif len(s) > 2 and s[:2] in ("SH", "SZ", "BJ"):
            out.append(f"{s[2:]}.{s[:2]}")
        else:
            out.append(s)
    return out


def build_schedule(calendar: list[str], start: str, end: str, horizon: int) -> list[str]:
    """从 start 起每隔 horizon 个交易日取一个信号日（非重叠批次）。"""
    idx = {d: i for i, d in enumerate(calendar)}
    sigs = [d for d in calendar if d >= start]
    if not sigs:
        return []
    first = sigs[0]
    out = [first]
    while True:
        j = idx[out[-1]] + horizon
        if j >= len(calendar):
            break
        if calendar[j] > end:
            break
        out.append(calendar[j])
    return out


def pick_top_n(scores: pd.Series, n: int, excluded: set[str]) -> list[str]:
    """按分数降序取前 N，跳过不可交易集合。"""
    picked: list[str] = []
    for symbol in scores.sort_values(ascending=False).index:
        if symbol in excluded:
            continue
        picked.append(str(symbol))
        if len(picked) >= n:
            break
    return picked


def compound(returns: Iterable[float]) -> float:
    nav = 1.0
    for r in returns:
        nav *= 1.0 + float(r)
    return nav - 1.0


def max_drawdown(returns: Iterable[float]) -> float:
    nav = np.cumprod(1.0 + np.asarray(list(returns), dtype=float))
    if nav.size == 0:
        return 0.0
    peak = np.maximum.accumulate(nav)
    return float((nav / peak - 1.0).min())


def hac_t(returns: Iterable[float], lag: int = 0) -> float:
    """Newey-West HAC t（lag=0 即普通 t）。"""
    r = np.asarray(list(returns), dtype=float)
    r = r[np.isfinite(r)]
    n = r.size
    if n < 3:
        return float("nan")
    mu = float(r.mean())
    e = r - mu
    gamma0 = float(e @ e) / n
    var = gamma0
    for k in range(1, min(lag, n - 1) + 1):
        gamma = float(e[k:] @ e[:-k]) / n
        var += 2.0 * (1.0 - k / (lag + 1.0)) * gamma
    if var <= 0:
        return float("nan")
    return mu / math.sqrt(var / n)


def block_bootstrap_ci(
    returns: Iterable[float], *, block: int = 3, draws: int = 1000, seed: int = 7
) -> tuple[float, float]:
    r = np.asarray(list(returns), dtype=float)
    r = r[np.isfinite(r)]
    n = r.size
    if n < 4:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    nblocks = max(1, math.ceil(n / block))
    means = np.empty(draws)
    for i in range(draws):
        starts = rng.integers(0, n, size=nblocks)
        sample = np.concatenate([r[s : s + block] for s in starts])[:n]
        means[i] = sample.mean()
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def probabilistic_sharpe(returns: Iterable[float]) -> float:
    """PSR（基准 SR=0），逐批收益口径。"""
    r = np.asarray(list(returns), dtype=float)
    r = r[np.isfinite(r)]
    n = r.size
    if n < 3 or r.std(ddof=0) == 0:
        return float("nan")
    sr = r.mean() / r.std(ddof=0)
    skew = float(pd.Series(r).skew())
    kurt = float(pd.Series(r).kurt()) + 3.0
    denom = math.sqrt(max(1e-12, 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr))
    from statistics import NormalDist

    return float(NormalDist().cdf(sr * math.sqrt(n - 1) / denom))


def summarize_batches(
    batch_rows: list[dict[str, Any]],
    *,
    horizon: int = DEFAULT_HORIZON,
    costs_bps: tuple[float, ...] = DEFAULT_COST_BPS,
) -> dict[str, Any]:
    """把批次明细汇总成报告（含三档成本）。"""
    if not batch_rows:
        return {"batches": 0}
    gross = np.array([row["gross"] for row in batch_rows], dtype=float)
    bench = np.array([row.get("bench", np.nan) for row in batch_rows], dtype=float)
    bench_zz = np.array([row.get("bench_zz", np.nan) for row in batch_rows], dtype=float)
    overlaps = np.array([row.get("overlap", np.nan) for row in batch_rows], dtype=float)
    months = [row["month"] for row in batch_rows]

    out: dict[str, Any] = {
        "batches": len(batch_rows),
        "gross_mean": float(np.nanmean(gross)),
        "win_batches": float(np.nanmean(gross > 0)),
        "overlap_prev": float(np.nanmean(overlaps)) if np.isfinite(overlaps).any() else None,
        "turnover_per_batch": float(1.0 - np.nanmean(overlaps)) if np.isfinite(overlaps).any() else None,
        "bench_hs300": compound(bench[np.isfinite(bench)]),
        "bench_zz1000": compound(bench_zz[np.isfinite(bench_zz)]),
        "monthly_gross": _monthly(months, gross),
        "batch_returns_gross": [round(float(x), 4) for x in gross],
        "signal_dates": [row["signal"] for row in batch_rows],
        "participation": _participation(batch_rows),
    }
    for bps in costs_bps:
        net = gross - bps / 1e4
        key = f"cost_{int(bps)}bp"
        total = compound(net)
        out[key] = {
            "total": total,
            "annualized": _annualize(total, len(net), horizon),
            "mdd": max_drawdown(net),
            "win_batches": float(np.nanmean(net > 0)),
            "avg_ret": float(np.nanmean(net)),
            "excess_hs300": total - out["bench_hs300"],
            "excess_zz1000": total - out["bench_zz1000"],
            "t_stat": hac_t(net, lag=0),
            "hac_t": hac_t(net, lag=1),
            "bootstrap_ci": list(block_bootstrap_ci(net)),
            "psr": probabilistic_sharpe(net),
            "monthly": _monthly(months, net),
        }
    return out


def rigor_from_batches(
    per_top: dict[str, list[dict[str, Any]]],
    *,
    top_ns: tuple[int, ...] = DEFAULT_TOP_NS,
    cost_bps: tuple[float, ...] = DEFAULT_COST_BPS,
) -> dict[str, Any]:
    """P4 机构闸门：TopN 批次矩阵 CSCV PBO + DSR + HAC + 高成本净收益。"""
    try:
        from backend.scripts.eval.stat_tools import deflated_sharpe_ratio, pbo_cscv
    except Exception as exc:  # noqa: BLE001
        return {"sufficient": False, "reason": f"stat_tools unavailable: {exc}"}
    if not top_ns or not cost_bps:
        return {"sufficient": False, "reason": "无 TopN/成本网格"}
    ref_cost = float(sorted(cost_bps)[len(cost_bps) // 2]) / 1e4
    high_cost = float(max(cost_bps)) / 1e4
    series: dict[int, pd.Series] = {}
    high_mean: dict[int, float] = {}
    for n in top_ns:
        rows = per_top.get(str(n)) or []
        if len(rows) < 2:
            continue
        s = pd.Series(
            [float(r["gross"]) - ref_cost for r in rows],
            index=[str(r["signal"]) for r in rows],
        )
        series[int(n)] = s
        high_mean[int(n)] = float(np.mean([float(r["gross"]) - high_cost for r in rows]))
    if len(series) < 2:
        return {"sufficient": False, "reason": f"参数组合不足（{len(series)} < 2）"}
    matrix = pd.concat(series, axis=1).dropna()
    if matrix.shape[0] < 20 or matrix.shape[1] < 2:
        return {
            "sufficient": False,
            "reason": f"PBO 矩阵不足（T={matrix.shape[0]}，N={matrix.shape[1]}）",
            "n_periods": int(matrix.shape[0]),
            "n_params": int(matrix.shape[1]),
        }

    def _sharpe(x: pd.Series) -> float:
        sd = float(x.std(ddof=1))
        return float(x.mean() / sd) if sd > 0 else float("nan")

    sharpes = {int(c): _sharpe(matrix[c]) for c in matrix.columns}
    best_n = max(sharpes, key=lambda k: sharpes[k] if np.isfinite(sharpes[k]) else -1e9)
    best = matrix[best_n]
    n_trials = max(1, len(top_ns) * len(cost_bps))
    pbo = pbo_cscv(matrix.to_numpy(dtype=float), n_splits=10)
    dsr = deflated_sharpe_ratio(best.to_numpy(dtype=float), n_trials=n_trials)
    best_hac = hac_t(best.to_numpy(dtype=float), lag=1)
    high_net = high_mean.get(best_n, float("nan"))
    checks = {
        "pbo_low": bool(pbo.get("sufficient") and float(pbo.get("pbo")) <= 0.25),
        "dsr_095": bool(dsr.get("sufficient") and float(dsr.get("dsr")) >= 0.95),
        "hac_t_ge_2": bool(np.isfinite(best_hac) and best_hac >= 2.0),
        "net_positive_high_cost": bool(np.isfinite(high_net) and high_net > 0),
    }
    if all(checks.values()):
        action = "promote"
    elif pbo.get("sufficient") and float(pbo.get("pbo")) >= 0.5:
        action = "block"
    elif sum(checks.values()) >= 2:
        action = "hold"
    else:
        action = "watch"
    return {
        "sufficient": True,
        "action": action,
        "checks": checks,
        "best_topn": int(best_n),
        "reference_cost_bps": round(ref_cost * 1e4, 2),
        "high_cost_bps": round(high_cost * 1e4, 2),
        "n_trials": n_trials,
        "n_periods": int(matrix.shape[0]),
        "n_params": int(matrix.shape[1]),
        "pbo": pbo,
        "dsr": dsr,
        "hac_t": round(float(best_hac), 3) if np.isfinite(best_hac) else None,
        "best_sharpe": round(float(sharpes[best_n]), 4),
        "high_cost_net_pct": round(float(high_net), 4),
    }


def _annualize(total: float, batches: int, horizon: int) -> float:
    """按「批次数 × horizon 个交易日」折年。"""
    if batches <= 0 or horizon <= 0:
        return float("nan")
    days = batches * horizon
    if days <= 0 or total <= -1:
        return float("nan")
    return float((1.0 + total) ** (TRADING_DAYS / days) - 1.0)


def _monthly(months: list[str], returns: np.ndarray) -> list[dict[str, Any]]:
    frame = pd.DataFrame({"month": months, "ret": returns})
    frame = frame[np.isfinite(frame["ret"])]
    if frame.empty:
        return []
    grouped = frame.groupby("month")["ret"].apply(lambda s: compound(s.dropna()))
    return [{"month": str(k), "ret": round(float(v), 4)} for k, v in grouped.items()]


def _participation(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = [
        p for row in rows for p in row.get("participation", []) if p is not None and np.isfinite(p)
    ]
    if not values:
        return {"n": 0}
    arr = np.asarray(values, dtype=float)
    return {
        "n": int(arr.size),
        "median": float(np.median(arr)),
        "p95": float(np.percentile(arr, 95)),
        "max": float(arr.max()),
        "over_10pct": int((arr > 0.10).sum()),
    }


# ─────────────────────────────────────────────────────────────── data loader


@dataclass
class StrictEvalData:
    """按需加载价格/指数/mask，带进程内缓存。"""

    kline_dir: Path = KLINE
    delisted_kline_dir: Path = DELISTED_KLINE
    index_dir: Path = INDEX
    _price_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    _idx_day_cache: dict[str, dict[str, float]] = field(default_factory=dict)
    _st_sets: dict[str, set[str]] = field(default_factory=dict)
    _blocked: set[tuple[str, str]] | None = None
    _blocked_short: set[tuple[str, str]] | None = None
    _st_names: set[str] | None = None
    _snapshot_names: dict[str, str] | None = None
    _listing_start: dict[str, pd.Timestamp] | None = None

    def calendar(self, lo: str, hi: str) -> list[str]:
        days: set[str] = set()
        for root in (self.kline_dir, self.delisted_kline_dir):
            if not root.is_dir():
                continue
            for entry in root.iterdir():
                if not entry.name.startswith("dt="):
                    continue
                day = entry.name[3:]
                if lo <= day <= hi and (entry / "data.parquet").exists():
                    days.add(day)
        return sorted(days)

    def prices(self, day: str, columns: tuple[str, ...] = ("open", "close", "amount", "volume")) -> pd.DataFrame:
        if day not in self._price_cache:
            frames = []
            for root in (self.kline_dir, self.delisted_kline_dir):
                path = root / f"dt={day}" / "data.parquet"
                if path.is_file():
                    frames.append(pd.read_parquet(path, columns=["symbol", *columns]))
            if not frames:
                raise FileNotFoundError(f"daily prices missing for {day}")
            frame = pd.concat(frames, ignore_index=True)
            # 主表优先；退市表补主表没有的票
            self._price_cache[day] = frame.drop_duplicates("symbol", keep="first")
        return self._price_cache[day]

    def index_close(self, symbol: str, days: Iterable[str]) -> pd.Series:
        out: dict[str, float] = {}
        for day in days:
            if day not in self._idx_day_cache:
                path = self.index_dir / f"dt={day}" / "data.parquet"
                closes: dict[str, float] = {}
                if path.exists():
                    frame = pd.read_parquet(path, columns=["symbol", "close"])
                    closes = {
                        str(row["symbol"]): float(row["close"])
                        for _, row in frame.iterrows()
                        if pd.notna(row["close"])
                    }
                self._idx_day_cache[day] = closes
            hit = self._idx_day_cache[day].get(symbol)
            if hit is not None:
                out[day] = hit
        return pd.Series(out, dtype=float)

    def blocked_pairs(self) -> set[tuple[str, str]]:
        if self._blocked is None:
            frame = pd.read_parquet(TRADE_MASK)
            _col = "blocked_long_open" if "blocked_long_open" in frame.columns else "blocked_long"
            frame["dt"] = frame["dt"].astype(str)
            self._blocked = set(
                zip(frame.loc[frame[_col].astype(bool), "dt"], frame.loc[frame[_col].astype(bool), "symbol"], strict=True)
            )
        return self._blocked

    def blocked_short_pairs(self) -> set[tuple[str, str]]:
        if self._blocked_short is None:
            frame = pd.read_parquet(TRADE_MASK, columns=["dt", "symbol", "blocked_short"])
            frame["dt"] = frame["dt"].astype(str)
            self._blocked_short = set(
                zip(frame.loc[frame["blocked_short"], "dt"], frame.loc[frame["blocked_short"], "symbol"], strict=True)
            )
        return self._blocked_short

    def listing_start(self) -> dict[str, pd.Timestamp]:
        if self._listing_start is None:
            path = QDB / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
            out: dict[str, pd.Timestamp] = {}
            if path.is_file():
                try:
                    frame = pd.read_parquet(path, columns=["Symbol", "J_start"])
                    for sym, raw in zip(frame["Symbol"].astype(str), frame["J_start"], strict=True):
                        ts = pd.to_datetime(str(raw), format="%Y%m%d", errors="coerce")
                        if pd.notna(ts) and str(ts) > "1990-01-01":
                            out[sym] = ts
                except Exception:  # noqa: BLE001
                    out = {}
            self._listing_start = out
        return self._listing_start

    def is_new_listing(self, symbol: str, entry_day: str, days: int = 60) -> bool:
        start = self.listing_start().get(symbol)
        if start is None:
            return False
        return (pd.Timestamp(entry_day) - start).days < int(days)

    def st_name_set(self) -> set[str]:
        if self._st_names is None:
            frame = pd.read_parquet(SNAPSHOT, columns=["symbol", "name"])
            names = frame["name"].astype(str).str.upper().str.replace(" ", "", regex=False)
            self._st_names = set(frame.loc[names.str.contains("ST"), "symbol"].astype(str))
        return self._st_names

    def st_dates(self, symbol: str) -> set[str]:
        if symbol not in self._st_sets:
            path = ST_CACHE / f"{symbol}.parquet"
            out: set[str] = set()
            if path.exists():
                try:
                    frame = pd.read_parquet(path, columns=["time", "is_st"])
                    out = set(frame.loc[frame["is_st"], "time"].astype(str))
                except Exception:  # noqa: BLE001 — 单票缓存损坏不阻断全市场
                    out = set()
            self._st_sets[symbol] = out
        return self._st_sets[symbol]


# ─────────────────────────────────────────────────────────────── runner


def _delayed_exit_price(
    loader: StrictEvalData,
    cal: list[str],
    idx: int,
    symbol: str,
    horizon: int,
    max_delay: int,
    blocked_short: set[tuple[str, str]],
) -> tuple[float, str | None, int]:
    """t+1+H 收盘卖出；跌停/停牌/无价顺延，最多 max_delay。"""
    for extra in range(0, max(0, int(max_delay)) + 1):
        j = idx + 1 + int(horizon) + extra
        if j >= len(cal):
            break
        day = cal[j]
        if (day, symbol) in blocked_short:
            continue
        try:
            frame = loader.prices(day).set_index("symbol")
        except FileNotFoundError:
            continue
        if symbol not in frame.index:
            continue
        row = frame.loc[symbol]
        close = float(row.get("close"))
        vol = float(row.get("volume", 0.0) or 0.0)
        if not np.isfinite(close) or close <= 0 or not np.isfinite(vol) or vol <= 0:
            continue
        return close, day, extra
    return float("nan"), None, -1


def evaluate_run(
    *,
    run_id: str,
    pred_path: str | Path | None = None,
    market: str = "CN",
    horizon: int = DEFAULT_HORIZON,
    segments: dict[str, tuple[str, str]] | None = None,
    top_ns: tuple[int, ...] = DEFAULT_TOP_NS,
    cost_bps: tuple[float, ...] = DEFAULT_COST_BPS,
    entry_price: str = "open",
    capital_per_name: float = 50_000.0,
    exit_max_delay: int = DEFAULT_EXIT_MAX_DELAY,
    data: StrictEvalData | None = None,
) -> dict[str, Any]:
    """计算一个 run 的严格评估报告（JSON 可序列化）。"""
    pred_file = Path(pred_path or (DATA_ROOT / "training_jobs" / run_id / "pred.parquet"))
    if not pred_file.exists():
        raise FileNotFoundError(f"pred.parquet not found: {pred_file}")
    loader = data or StrictEvalData()

    _pred_cols = ["symbol", "trade_date", "pred", "split"]
    try:
        pred = pd.read_parquet(pred_file, columns=_pred_cols)
    except Exception:
        pred = pd.read_parquet(pred_file, columns=["symbol", "trade_date", "pred"])
    pred["trade_date"] = pd.to_datetime(pred["trade_date"]).dt.strftime("%Y%m%d")
    pred["symbol"] = to_suffix(pred["symbol"])
    pred = pred.dropna(subset=["pred"])

    if segments is None:
        # 绝不能用 full pred 区间冒充 test：pred 覆盖 train/valid/test，
        # 否则晋升闸门会在样本内数据上给结论。
        if "split" not in pred.columns:
            raise ValueError("strict eval segments missing and pred.parquet has no split column")
        test_part = pred[pred["split"].astype(str).str.lower() == "test"]
        if test_part.empty:
            raise ValueError("strict eval pred.parquet has no test segment")
        segments = {"test": (test_part["trade_date"].min(), test_part["trade_date"].max())}

    report: dict[str, Any] = {
        "version": 1,
        "run_id": run_id,
        "market": market,
        "horizon_days": horizon,
        "entry_price": entry_price,
        "capital_per_name": capital_per_name,
        "cost_bps": list(cost_bps),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "segments": {k: {"start": v[0], "end": v[1]} for k, v in segments.items()},
        "results": {},
    }

    max_end = max(v[1] for v in segments.values())
    cal = loader.calendar(min(v[0] for v in segments.values()), _shift_day(max_end, horizon + 30))
    if not cal:
        raise ValueError("empty trading calendar")

    blocked = loader.blocked_pairs()
    blocked_short = loader.blocked_short_pairs()

    for seg_name, (lo, hi) in segments.items():
        sigs = build_schedule(cal, lo, hi, horizon)
        cal_idx = {d: i for i, d in enumerate(cal)}
        per_top: dict[str, list[dict[str, Any]]] = {str(n): [] for n in top_ns}
        prev_sel: dict[str, set[str]] = {str(n): set() for n in top_ns}
        for sig in sigs:
            i = cal_idx[sig]
            if i + 1 + horizon >= len(cal):
                continue
            entry, exit_ = cal[i + 1], cal[i + 1 + horizon]
            day_scores = pred[pred["trade_date"] == sig].set_index("symbol")["pred"]
            if day_scores.empty:
                continue
            entry_px = loader.prices(entry).set_index("symbol")
            for n in top_ns:
                excluded: set[str] = set()
                for symbol in day_scores.index:
                    # 只用 PIT ST 缓存；当前 ST 名称快照不能用于历史（前视）
                    if sig in loader.st_dates(symbol):
                        excluded.add(symbol)
                        continue
                    if loader.is_new_listing(symbol, entry):
                        excluded.add(symbol)
                        continue
                    if (entry, symbol) in blocked:
                        excluded.add(symbol)
                        continue
                    if symbol not in entry_px.index:
                        excluded.add(symbol)
                        continue
                sel = pick_top_n(day_scores, n, excluded)
                if not sel:
                    continue
                entry_col = "open" if entry_price == "open" else "close"
                entry_vals = entry_px.reindex(sel)[entry_col].to_numpy(dtype=float)
                _rets: list[float] = []
                _exit_days: list[str | None] = []
                for _sym, _entry in zip(sel, entry_vals, strict=True):
                    _close, _day, _extra = _delayed_exit_price(
                        loader, cal, i, _sym, horizon, exit_max_delay, blocked_short
                    )
                    _rets.append(_close / float(_entry) - 1.0 if np.isfinite(_entry) and _entry > 0 else np.nan)
                    _exit_days.append(_day)
                r = np.asarray(_rets, dtype=float)
                ok = np.isfinite(r)
                if ok.sum() < max(5, n // 3):
                    continue
                gross = float(np.nanmean(r))
                amount = entry_px.reindex(sel)["amount"].to_numpy()
                participation = [
                    float(capital_per_name / (a * 1e4)) if a and a > 0 else None for a in amount
                ]
                bench = _bench_return(loader, "000300.SH", entry, exit_)
                bench_zz = _bench_return(loader, "000852.SH", entry, exit_)
                overlap = (
                    len(prev_sel[str(n)] & set(sel)) / len(sel) if prev_sel[str(n)] else np.nan
                )
                prev_sel[str(n)] = set(sel)
                per_top[str(n)].append(
                    {
                        "signal": sig,
                        "entry": entry,
                        "exit": exit_,
                        "exit_delayed": int(sum(d != exit_ for d in _exit_days)),
                        "gross": gross,
                        "bench": bench,
                        "bench_zz": bench_zz,
                        "overlap": overlap,
                        "month": entry[:6],
                        "names": int(ok.sum()),
                        "participation": participation,
                    }
                )
        report["results"][seg_name] = {
            f"top{n}": summarize_batches(per_top[str(n)], horizon=horizon, costs_bps=cost_bps)
            for n in top_ns
        }
        report["results"][seg_name]["rigor"] = rigor_from_batches(
            per_top, top_ns=top_ns, cost_bps=cost_bps
        )

    return report


def _shift_day(day: str, days: int) -> str:
    """把 YYYYMMDD 往后推 N 个自然日（只用于给日历取上界，不做交易日推算）。"""
    from datetime import timedelta

    try:
        dt = datetime.strptime(day, "%Y%m%d")
    except ValueError:
        return day
    return (dt + timedelta(days=days)).strftime("%Y%m%d")


def _bench_return(loader: StrictEvalData, symbol: str, entry: str, exit_: str) -> float:
    close = loader.index_close(symbol, [entry, exit_])
    if len(close) < 2 or close.get(entry, 0) <= 0:
        return float("nan")
    return float(close[exit_] / close[entry] - 1.0)


def dump_report(report: dict[str, Any], out_path: str | Path) -> None:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
