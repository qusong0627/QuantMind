#!/usr/bin/env python3
"""T+N 模型严格可交易性回测（可复跑）。

把「模型自报的 rank_ic」翻译成「扣费、过可交易性闸、非重叠 cohort 的真实收益」。

口径（与本仓 backtest_engine 一致的部分复用 `limit_pct`）：
  - 信号日 T 取 pred 排序 topN；**T+1 开盘买入，T+N+1 收盘卖出**
    （与训练标签 ``close(T+N+1)/open(T+1)-1`` 对齐）
  - 价格：``daily_forward``（前复权）open/close
  - 可交易性闸：
      * T+1 停牌（volume=0 或缺失）—— 买不到
      * T+1 开盘价 >= 涨停价 —— 买不进（含主板 ST 5%→10% 的 2026-07-06 切换）
      * T 日 ST —— 剔除
  - 成本：默认双边 10bp（佣金 3bp×2 + 印花 5bp 卖出），可加滑点
  - 基准：同池同日全部可交易标的等权
  - 显著性：非重叠 cohort（步长 = 持有天数）t 检验，避免重叠标签放大 t

用法::

    # 回测：用模型目录下的 pred.parquet（训练期批量预测）
    docker exec -w /app quantmind python backend/scripts/t20_tradability_backtest.py \
        --model-id mdl_cust_train_20261124055454_f0b41b4e_f7a7a5bd \
        --user-id 10000001 --hold 20 --top-n 30 50 100

    # 实盘记录：用 pred_daily（每日推理产物），只跑已到期 cohort
    ... --source pred_daily --start 20260901 --end 20261123

    # 只用 pred_daily 里已到期的部分，输出逐批明细
    ... --source pred_daily --detail
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

KLINE_DEFAULT = Path("/data/quantdb/1_kline_data/daily_forward")
ST_HISTORY_DEFAULT = "/data/quantdb/2_base_sector/st_history.parquet"
MODELS_ROOT_DEFAULT = "/app/models/users/default"


def to_suffix(code: str) -> str:
    c = str(code).strip().upper()
    if len(c) > 2 and c[:2] in ("SH", "SZ", "BJ"):
        return f"{c[2:]}.{c[:2]}"
    return c


def limit_pct(symbol: str, is_st: bool, trade_date: str) -> float:
    """当日涨跌幅限制。优先复用 backtest_engine 的口径，失败时回落本地实现。"""
    try:
        from backend.services.simulation.services.local_market_data import limit_pct as _lp

        d = date(int(trade_date[:4]), int(trade_date[4:6]), int(trade_date[6:]))
        prefixed = f"{symbol.split('.')[1]}{symbol.split('.')[0]}" if "." in symbol else symbol
        return float(_lp(prefixed, is_st=is_st, trade_date=d))
    except Exception:  # noqa: BLE001
        s = symbol.split(".")[0]
        if s[:3] in ("688", "689", "300", "301", "302"):
            return 0.20
        if s[:1] in ("4", "8"):
            return 0.30
        if is_st and trade_date < "20260706":
            return 0.05
        return 0.10


def load_panel(kline: Path, lo: str, hi: str):
    dates = sorted(
        p.name.split("=")[1]
        for p in kline.glob("dt=*")
        if lo <= p.name.split("=")[1] <= hi
    )
    frames = []
    for d in dates:
        p = kline / f"dt={d}" / "data.parquet"
        if p.exists():
            x = pd.read_parquet(p, columns=["symbol", "open", "close", "volume"])
            x["date"] = d
            frames.append(x)
    if not frames:
        raise SystemExit("价格分区为空，检查 --kline-dir / 日期范围")
    px = pd.concat(frames, ignore_index=True)
    px = px[px["symbol"].str.endswith((".SH", ".SZ", ".BJ"))]
    op = px.pivot_table(index="date", columns="symbol", values="open")
    cl = px.pivot_table(index="date", columns="symbol", values="close")
    vo = px.pivot_table(index="date", columns="symbol", values="volume")
    return op, cl, vo, sorted(cl.index)


def load_st(path: str, dates: set[str]) -> set[tuple[str, str]]:
    st = pd.read_parquet(path)
    st = st[pd.to_numeric(st["is_st"], errors="coerce").fillna(0) > 0].copy()
    st["d"] = pd.to_datetime(st["date"]).dt.strftime("%Y%m%d")
    st = st[st["d"].isin(dates)]
    return set(zip(st["d"], st["symbol"]))


def load_preds(model_dir: Path, source: str, days: list[str]) -> dict[str, pd.Series]:
    """返回 {交易日: Series(index=代码, values=分数)}。"""
    out: dict[str, pd.Series] = {}
    if source == "pred_parquet":
        f = model_dir / "pred.parquet"
        if not f.exists():
            raise SystemExit(f"缺少 {f}")
        df = pd.read_parquet(f, columns=["symbol", "trade_date", "pred"])
        df["d"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y%m%d")
        df["sym"] = df["symbol"].map(to_suffix)
        for d, g in df.groupby("d"):
            out[d] = g.drop_duplicates("sym").set_index("sym")["pred"].astype(float)
    else:
        for p in sorted((model_dir / "pred_daily").glob("dt=*")):
            d = p.name.split("=")[1]
            f = p / "data.parquet"
            if f.exists():
                g = pd.read_parquet(f)
                g["sym"] = g["symbol"].map(to_suffix)
                out[d] = g.drop_duplicates("sym").set_index("sym")["score"].astype(float)
    keep = set(days)
    return {d: s for d, s in out.items() if d in keep}


def run(
    preds: dict[str, pd.Series],
    op: pd.DataFrame,
    cl: pd.DataFrame,
    vo: pd.DataFrame,
    days: list[str],
    st_set: set[tuple[str, str]],
    hold: int,
    top_ns: list[int],
    cost: float,
) -> pd.DataFrame:
    pos = {d: i for i, d in enumerate(days)}
    rows = []
    for d, score in sorted(preds.items()):
        i = pos.get(d)
        if i is None or i + hold + 1 >= len(days):
            continue
        db, dsel = days[i + 1], days[i + hold + 1]
        syms = [s for s in score.index if s in cl.columns]
        if len(syms) < 200:
            continue
        o = op.loc[db, syms]
        v = vo.loc[db, syms]
        cs = cl.loc[dsel, syms]
        cp = cl.loc[d, syms]
        base = o.notna() & cs.notna() & (v.fillna(0) > 0) & (o > 0)
        buyable = pd.Series(True, index=o.index)
        for sym in syms:
            if not base.get(sym, False):
                continue
            is_st = (d, sym) in st_set
            lim = round(float(cp[sym]) * (1 + limit_pct(sym, is_st, db)), 2)
            if float(o[sym]) >= lim - 1e-6:
                buyable[sym] = False
        not_st = pd.Series({sym: (d, sym) not in st_set for sym in syms})
        ok = base & buyable & not_st
        elig = ok[ok].index.tolist()
        if len(elig) < 200:
            continue
        fwd = (cs[elig] / o[elig] - 1.0).astype(float)
        row = {"signal_date": d, "buy_date": db, "sell_date": dsel, "bench": float(fwd.mean())}
        ranked = [s for s in score.sort_values(ascending=False).index if s in set(elig)]
        for n in top_ns:
            sel = ranked[:n]
            row[f"top{n}"] = float(fwd.reindex(sel).mean()) if sel else np.nan
        rows.append(row)
    r = pd.DataFrame(rows)
    if r.empty:
        raise SystemExit("没有可评估的 cohort（检查日期范围/持有天数）")
    for n in top_ns:
        r[f"top{n}_net"] = r[f"top{n}"] - cost
        r[f"top{n}_excess"] = r[f"top{n}_net"] - r["bench"]
    return r


def summarize(r: pd.DataFrame, top_ns: list[int], hold: int) -> dict:
    step = hold + 1
    nonoverlap = r.iloc[[k for k in range(len(r)) if k % step == 0]]
    out: dict = {
        "cohorts": int(len(r)),
        "date_range": [r["signal_date"].min(), r["signal_date"].max()],
        "bench_mean": round(float(r["bench"].mean()) * 100, 2),
        "nonoverlap_cohorts": int(len(nonoverlap)),
        "metrics": {},
    }
    for n in top_ns:
        ex = nonoverlap[f"top{n}_excess"]
        t = (
            float(ex.mean() / (ex.std(ddof=1) / np.sqrt(len(ex))))
            if len(ex) > 2 and ex.std(ddof=1) > 0
            else float("nan")
        )
        eq = (1 + nonoverlap[f"top{n}_net"]).cumprod()
        out["metrics"][f"top{n}"] = {
            "net_mean_pct": round(float(r[f"top{n}_net"].mean()) * 100, 2),
            "excess_mean_pct": round(float(r[f"top{n}_excess"].mean()) * 100, 2),
            "win_pct": round(float((r[f"top{n}_excess"] > 0).mean()) * 100, 1),
            "nonoverlap_excess_pct": round(float(ex.mean()) * 100, 2),
            "nonoverlap_t": round(t, 2) if t == t else None,
            "nonoverlap_cum_pct": round(float(eq.iloc[-1] - 1) * 100, 2),
            "nonoverlap_mdd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-id", required=True)
    ap.add_argument("--user-id", default="10000001")
    ap.add_argument("--models-root", default=MODELS_ROOT_DEFAULT)
    ap.add_argument("--source", choices=["pred_parquet", "pred_daily"], default="pred_parquet")
    ap.add_argument("--hold", type=int, default=20, help="持有交易日数（T+N）")
    ap.add_argument("--top-n", type=int, nargs="+", default=[30, 50, 100])
    ap.add_argument("--start", default=None, help="YYYYMMDD，含")
    ap.add_argument("--end", default=None, help="YYYYMMDD，含")
    ap.add_argument("--cost-bp", type=float, default=10.0)
    ap.add_argument("--kline-dir", default=str(KLINE_DEFAULT))
    ap.add_argument("--st-history", default=ST_HISTORY_DEFAULT)
    ap.add_argument("--detail", action="store_true", help="打印逐批明细")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args()

    model_dir = Path(args.models_root) / args.user_id / args.model_id
    if not model_dir.is_dir():
        raise SystemExit(f"模型目录不存在: {model_dir}")

    lo = args.start or "20200101"
    hi = args.end or "20301231"
    # 价格面板要覆盖 T+N 的卖出日，故上界在信号上界之后再放 ~4 个月
    panel_hi = hi
    if args.end:
        import datetime as _dt

        e = _dt.datetime.strptime(args.end, "%Y%m%d") + _dt.timedelta(days=150)
        panel_hi = e.strftime("%Y%m%d")
    op, cl, vo, days = load_panel(Path(args.kline_dir), lo, panel_hi)
    st_set = load_st(args.st_history, set(days))
    preds = load_preds(model_dir, args.source, days)
    if not preds:
        raise SystemExit("指定范围内没有预测")

    r = run(preds, op, cl, vo, days, st_set, args.hold, args.top_n, args.cost_bp / 10000.0)
    if args.start:
        r = r[r["signal_date"] >= args.start]
    if args.end:
        r = r[r["signal_date"] <= args.end]
    if r.empty:
        raise SystemExit("过滤后没有 cohort（区间内无已到期样本）")

    out = {
        "model_id": args.model_id,
        "source": args.source,
        "hold": args.hold,
        "cost_bp": args.cost_bp,
        **summarize(r, args.top_n, args.hold),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if args.detail:
        cols = ["signal_date", "sell_date", "bench"] + [f"top{n}_net" for n in args.top_n]
        print(r[cols].to_string(index=False))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
