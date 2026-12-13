"""OSS 单容器模式下的本地因子子进程执行器。

当运行环境未部署独立 Docker 沙箱镜像（如 OSS 单容器部署）时，
为 `container_runner` 的 `factor` 模式提供独立临时目录子进程回退，
支持 `functional_metrics`、`functional_values`、`series` 三种结果模式。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_FACTOR_WORKER_SCRIPT = r'''
import json
import os
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

req_path = sys.argv[1]
out_dir = Path(sys.argv[2])
out_dir.mkdir(parents=True, exist_ok=True)
req = json.loads(Path(req_path).read_text(encoding="utf-8"))

mode = req.get("factor_result_mode", "functional_metrics")
code = req["code"]
run_id = req["run_id"]

if mode == "series":
    frame = pd.read_pickle(req["factor_input_path"])
    ns = {"pd": pd, "np": np}
    exec(compile(code, "<factor>", "exec"), ns)
    factor_cls = None
    for v in ns.values():
        if isinstance(v, type) and v.__name__ != "Factor" and (
            hasattr(v, "compute") or hasattr(v, "calculate")
        ):
            factor_cls = v
            break
    if factor_cls is None:
        factor_cls = ns.get("Factor")
    if factor_cls is None:
        raise RuntimeError("No Factor class found in factor code")
    inst = factor_cls()
    fn = getattr(inst, "compute", None) or getattr(inst, "calculate", None)
    res = fn(frame)
    if isinstance(res, pd.DataFrame):
        res = res.iloc[:, 0]
    arr = np.asarray(res, dtype="<f8")
    if len(arr) != len(frame):
        arr = np.asarray(pd.Series(res).reindex(frame.index), dtype="<f8")
    (out_dir / "factor_series.bin").write_bytes(arr.tobytes())
    sys.exit(0)

# functional_metrics / functional_values
workdir = out_dir / "work"
workdir.mkdir(parents=True, exist_ok=True)
os.chdir(str(workdir))

parquet_path = req.get("factor_data_path")
h5_fallback = req.get("factor_h5_path")
needs_legacy_h5 = ("read_hdf" in code) or (".h5" in code)
if parquet_path and Path(parquet_path).is_file():
    try:
        os.symlink(parquet_path, workdir / "daily_pv.parquet")
    except OSError:
        shutil.copy2(parquet_path, workdir / "daily_pv.parquet")
if needs_legacy_h5:
    if h5_fallback and Path(h5_fallback).is_file():
        try:
            os.symlink(h5_fallback, workdir / "daily_pv.h5")
        except OSError:
            shutil.copy2(h5_fallback, workdir / "daily_pv.h5")
    elif parquet_path and Path(parquet_path).is_file() and not (workdir / "daily_pv.h5").exists():
        df_tmp = pd.read_parquet(parquet_path)
        df_tmp.to_hdf(str(workdir / "daily_pv.h5"), key="data", mode="w")

ns = {"__name__": "__main__", "pd": pd, "np": np}
exec(compile(code, "<factor>", "exec"), ns)

factor_df = None
if (workdir / "result.parquet").is_file():
    factor_df = pd.read_parquet(str(workdir / "result.parquet"))
elif (workdir / "result.h5").is_file():
    factor_df = pd.read_hdf(str(workdir / "result.h5"))
else:
    calc_fns = [
        v for k, v in ns.items()
        if callable(v) and k.startswith("calculate")
    ]
    if calc_fns:
        try:
            res = calc_fns[0]()
            if isinstance(res, (pd.DataFrame, pd.Series)):
                factor_df = res
        except TypeError:
            pass
    if factor_df is None:
        for f in sorted(workdir.iterdir()):
            if f.suffix == ".parquet" and f.name != "daily_pv.parquet":
                factor_df = pd.read_parquet(str(f))
                break
            if f.suffix == ".h5" and f.name != "daily_pv.h5":
                factor_df = pd.read_hdf(str(f))
                break

if factor_df is None:
    raise RuntimeError("Factor code produced no result.parquet/result.h5 or DataFrame output")
if isinstance(factor_df, pd.DataFrame):
    factor_s = factor_df.iloc[:, 0]
else:
    factor_s = pd.Series(factor_df)
factor_s = pd.to_numeric(factor_s, errors="coerce").astype("float64")

if not isinstance(factor_s.index, pd.MultiIndex) or factor_s.index.nlevels < 2:
    raise RuntimeError("Factor output must have a (datetime, instrument) MultiIndex")

# Normalize MultiIndex to (datetime, instrument_lower)
lvl0 = factor_s.index.get_level_values(0)
lvl1 = factor_s.index.get_level_values(1)
try:
    dt_idx = pd.to_datetime(lvl0)
    inst_idx = pd.Index([str(x).lower() for x in lvl1])
except Exception:
    dt_idx = pd.to_datetime(lvl1)
    inst_idx = pd.Index([str(x).lower() for x in lvl0])
factor_s.index = pd.MultiIndex.from_arrays([dt_idx, inst_idx], names=["datetime", "instrument"])
factor_s = factor_s[~factor_s.index.duplicated(keep="last")].sort_index()

start_date = req.get("start_date")
end_date = req.get("end_date")
if start_date:
    factor_s = factor_s[factor_s.index.get_level_values(0) >= pd.Timestamp(start_date)]
if end_date:
    factor_s = factor_s[factor_s.index.get_level_values(0) <= pd.Timestamp(end_date)]

universe_symbols = req.get("universe_symbols")
if universe_symbols:
    allowed = {str(s).lower() for s in universe_symbols}
    factor_s = factor_s[factor_s.index.get_level_values(1).isin(allowed)]

if mode == "functional_values":
    out_df = factor_s.rename("factor").to_frame()
    out_df.to_parquet(out_dir / "factor_values.parquet")
    sys.exit(0)

# Load prices to compute forward returns and metrics
if parquet_path and Path(parquet_path).is_file():
    price_df = pd.read_parquet(parquet_path)
else:
    price_df = pd.read_hdf(str(workdir / "daily_pv.h5"))

close_col = next((c for c in ("$close", "close", "Close") if c in price_df.columns), None)
if close_col is None:
    raise RuntimeError("Panel data missing close price column")

p_lvl0 = price_df.index.get_level_values(0)
p_lvl1 = price_df.index.get_level_values(1)
try:
    p_dt = pd.to_datetime(p_lvl0)
    p_inst = pd.Index([str(x).lower() for x in p_lvl1])
except Exception:
    p_dt = pd.to_datetime(p_lvl1)
    p_inst = pd.Index([str(x).lower() for x in p_lvl0])

close_s = pd.Series(
    pd.to_numeric(price_df[close_col], errors="coerce").to_numpy(dtype="float64"),
    index=pd.MultiIndex.from_arrays([p_dt, p_inst], names=["datetime", "instrument"]),
)
close_s = close_s[~close_s.index.duplicated(keep="last")].sort_index()
fwd_ret = close_s.groupby(level=1).pct_change().groupby(level=1).shift(-1)

common = factor_s.index.intersection(fwd_ret.index)
f_vals = factor_s.loc[common]
r_vals = fwd_ret.loc[common]
valid = (
    np.isfinite(f_vals.to_numpy())
    & np.isfinite(r_vals.to_numpy())
    & (np.abs(r_vals.to_numpy()) <= 0.35)
)
if int(valid.sum()) < 100:
    raise RuntimeError("Fewer than 100 finite factor/return observations remain")

f_vals = f_vals.iloc[np.flatnonzero(valid)]
r_vals = r_vals.iloc[np.flatnonzero(valid)]

df_pair = pd.DataFrame({"factor": f_vals, "return": r_vals})
df_pair["date"] = df_pair.index.get_level_values(0)
df_pair["f_rank"] = df_pair.groupby("date")["factor"].rank(pct=True)
df_pair["r_rank"] = df_pair.groupby("date")["return"].rank(pct=True)

daily_counts = df_pair.groupby("date").size()
eligible_dates = daily_counts[daily_counts >= 10].index
df_pair = df_pair[df_pair["date"].isin(eligible_dates)]

def _daily_corr(g, c1, c2):
    if g[c1].std() == 0 or g[c2].std() == 0:
        return np.nan
    return g[c1].corr(g[c2])

daily_ic = df_pair.groupby("date").apply(lambda g: _daily_corr(g, "factor", "return")).dropna()
daily_rank_ic = df_pair.groupby("date").apply(lambda g: _daily_corr(g, "f_rank", "r_rank")).dropna()
if daily_rank_ic.empty:
    raise RuntimeError("Daily information coefficient could not be computed")

ic_mean = float(daily_ic.mean()) if len(daily_ic) else float(daily_rank_ic.mean())
rank_ic_median = float(daily_rank_ic.median())
ic_std = float(daily_ic.std(ddof=1)) if len(daily_ic) > 1 else 0.0
rank_ic_std = float(daily_rank_ic.std(ddof=1)) if len(daily_rank_ic) > 1 else 0.0
icir = float(ic_mean / (ic_std + 1e-8))
rank_icir = float(rank_ic_median / (rank_ic_std + 1e-8))

from backend.services.engine.alpha_agent.statistical.costs import (
    daily_turnover_long,
    net_rank_ic,
)
from backend.services.engine.alpha_agent.factor_job_series import build_factor_series

cost_rate = float(req.get("factor_cost_rate") or 0.0015)
daily_long_gross = df_pair[df_pair["f_rank"] >= 0.7].groupby("date")["return"].mean().dropna()
turnover = daily_turnover_long(df_pair["factor"], min_names=10).reindex(daily_long_gross.index)
daily_long_net = daily_long_gross - turnover.fillna(0.0) * cost_rate
gross_annual_return = float(daily_long_gross.mean() * 252) if len(daily_long_gross) else None
annual_return = float(daily_long_net.mean() * 252) if len(daily_long_net) else None
sharpe = None
max_dd = None
if len(daily_long_net) > 1:
    vol = float(daily_long_net.std(ddof=1))
    sharpe = float(daily_long_net.mean() / (vol + 1e-8) * np.sqrt(252))
    equity = (1.0 + daily_long_net).cumprod()
    dd = (equity.cummax() - equity) / equity.cummax()
    max_dd = float(dd.max()) if len(dd) else None

net_ric, net_ric_days = net_rank_ic(
    df_pair["factor"], df_pair["return"], cost_rate=cost_rate, min_names=10
)
net_ric_val = round(float(net_ric), 6) if net_ric is not None else None
metrics = {
    "ic": round(ic_mean, 6),
    "ic_mean": round(ic_mean, 6),
    "rank_ic": round(rank_ic_median, 6),
    "rank_ic_median": round(rank_ic_median, 6),
    "icir": round(icir, 6),
    "rank_icir": round(rank_icir, 6),
    "net_rank_ic": net_ric_val,
    "net_rank_ic_mean": net_ric_val,
    "net_rank_ic_days": int(net_ric_days),
    "annual_return": round(annual_return, 6) if annual_return is not None else None,
    "gross_annual_return": round(gross_annual_return, 6) if gross_annual_return is not None else None,
    "sharpe_ratio": round(sharpe, 6) if sharpe is not None else None,
    "max_drawdown": round(max_dd, 6) if max_dd is not None else None,
    "observations": int(len(df_pair)),
    "n_dates": int(len(daily_rank_ic)),
}
result_payload = {"run_id": run_id, "metrics": metrics}
if req.get("factor_include_series"):
    result_payload["series"] = build_factor_series(
        df_pair["factor"],
        df_pair["return"],
        cost_rate=cost_rate,
        max_points=int(req.get("factor_series_max_points", 750)),
    )

(out_dir / "result.json").write_text(
    json.dumps(result_payload, ensure_ascii=False), encoding="utf-8"
)
'''


def run_local_factor_sandbox(
    payload: dict[str, Any],
    *,
    timeout_sec: int = 600,
    cancel_event: threading.Event | None = None,
) -> tuple[int, dict[str, bytes], str]:
    """使用独立临时目录和子进程执行单次因子评估，返回 (rc, outputs, logs)。"""
    from backend.services.engine.routers import alpha_agent as alpha_router

    req = {
        "run_id": payload["run_id"],
        "code": payload["code"],
        "factor_result_mode": payload.get("_factor_result_mode", "functional_metrics"),
        "factor_include_series": bool(payload.get("_factor_include_series")),
        "factor_series_max_points": payload.get("_factor_series_max_points", 750),
        "factor_cost_rate": payload.get("_factor_cost_rate"),
        "factor_input_path": payload.get("_factor_input_path"),
        "factor_data_path": payload.get("_factor_data_path"),
        "factor_h5_path": alpha_router._resolve_factor_h5_path_for_market("a_share"),
        "start_date": payload.get("start_date"),
        "end_date": payload.get("end_date"),
        "universe_symbols": payload.get("_factor_universe_symbols"),
    }

    with tempfile.TemporaryDirectory(prefix="qm_local_factor_") as tmpdir:
        tmp = Path(tmpdir)
        req_file = tmp / "request.json"
        out_dir = tmp / "output"
        script_file = tmp / "worker.py"
        req_file.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
        script_file.write_text(_FACTOR_WORKER_SCRIPT, encoding="utf-8")

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["OMP_NUM_THREADS"] = "1"
        env["MKL_NUM_THREADS"] = "1"

        proc = subprocess.Popen(
            [sys.executable, str(script_file), str(req_file), str(out_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
        deadline = time.monotonic() + timeout_sec
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return -1, {}, "Factor evaluation cancelled"
            if time.monotonic() > deadline:
                proc.kill()
                return -1, {}, f"Factor evaluation timed out after {timeout_sec}s"
            time.sleep(0.25)

        logs = proc.stdout.read() if proc.stdout else ""
        outputs: dict[str, bytes] = {}
        if out_dir.is_dir():
            for name in ("result.json", "factor_series.bin", "factor_values.parquet"):
                p = out_dir / name
                if p.is_file():
                    outputs[name] = p.read_bytes()
        return int(proc.returncode or 0), outputs, logs
