"""P1.3：退市股 L1 因子回填（技术面重算 + 安全合并）。

流程：
1. 对目标日期调用 ``l1_factors.compute --include-delisted`` 写临时目录；
2. 只挑 PIT universe 标记为退市的行；
3. **只写独立数据集** ``6_ml_datasets/l1_factors_delisted``，绝不修改上游
   ``l1_factors``（QuantDB 主因子库只读；避免一次局部回填污染全量口径）；
4. 可选重跑 coverage audit。

默认 dry-run；加 ``--apply`` 才写主库。估值/行业/概念缺失列保持 NaN，不伪造。
"""

from __future__ import annotations

import argparse
import shutil
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

from backend.scripts.l1_factors.compute import (
    _partition_dates,
    compute_date,
    default_quantdb_root,
)


def delisted_symbols(root: Path) -> set[str]:
    import duckdb

    path = root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet"
    if not path.is_file():
        raise SystemExit(f"PIT universe missing: {path}；先运行 build_pit_universe.py")
    with duckdb.connect() as con:
        rows = con.execute(
            "SELECT DISTINCT symbol FROM read_parquet(?) WHERE delisted", [str(path)]
        ).fetchall()
    return {str(r[0]) for r in rows}


def build_overlay(root: Path, overlay: Path) -> Path:
    """构建 daily_forward/daily_backward 的 union 根目录；其余目录 symlink。

    不修改忽略在 git 外的 l1_factors/compute.py；用文件系统视图喂原计算器。
    """
    import os

    if overlay.exists():
        shutil.rmtree(overlay)
    overlay.mkdir(parents=True)
    kline = overlay / "1_kline_data"
    kline.mkdir()
    for child in (root / "1_kline_data").iterdir():
        if child.name in ("daily_forward", "daily_backward"):
            continue
        (kline / child.name).symlink_to(child, target_is_directory=child.is_dir())
    for child in root.iterdir():
        if child.name == "1_kline_data":
            continue
        (overlay / child.name).symlink_to(child, target_is_directory=child.is_dir())
    for sub in ("daily_forward", "daily_backward"):
        dst = kline / sub
        dst.mkdir()
        main = root / "1_kline_data" / sub
        extra = root / "1_kline_data" / f"{sub}_delisted"
        dates = set()
        for src in (main, extra):
            if src.is_dir():
                dates.update(p.name[3:] for p in src.iterdir() if p.name.startswith("dt="))
        for day in sorted(dates):
            main_p = main / f"dt={day}" / "data.parquet"
            extra_p = extra / f"dt={day}" / "data.parquet"
            out_p = dst / f"dt={day}" / "data.parquet"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if main_p.is_file() and extra_p.is_file():
                frames = [pd.read_parquet(main_p), pd.read_parquet(extra_p)]
                pd.concat(frames, ignore_index=True).drop_duplicates(
                    ["symbol", "time"], keep="first"
                ).to_parquet(out_p, index=False)
            elif main_p.is_file():
                os.symlink(main_p, out_p)
            elif extra_p.is_file():
                os.symlink(extra_p, out_p)
    return overlay


def _compute_one(args: tuple[str, str, str]) -> tuple[str, int, str | None]:
    day, root_s, out_s = args
    try:
        frame = compute_date(day, quantdb_root=Path(root_s), out_dir=Path(out_s))
        return day, len(frame), None
    except Exception as exc:  # noqa: BLE001
        return day, 0, f"{type(exc).__name__}: {exc}"


def merge_day(
    main_path: Path,
    delisted_path: Path,
    symbols: set[str],
    *,
    backup_root: Path,
    apply: bool,
) -> dict:
    """把临时输出中的退市行合并进主分区；返回统计。"""
    tmp = pd.read_parquet(delisted_path)
    extra = tmp[tmp["symbol"].astype(str).isin(symbols)].copy()
    if extra.empty:
        return {"day": main_path.parent.name, "added": 0, "replaced": 0, "written": False}
    if not main_path.is_file():
        base = extra
        replaced = 0
    else:
        base = pd.read_parquet(main_path)
        replaced = int(base["symbol"].astype(str).isin(symbols).sum())
        base = base[~base["symbol"].astype(str).isin(symbols)]
        base = pd.concat([base, extra], ignore_index=True)
    # 列对齐：临时/主表都应 119 列；多出的列丢弃，缺的列不补
    common = [c for c in base.columns if c in tmp.columns or c == "symbol"]
    base = base[common].sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)
    written = False
    if apply:
        if main_path.is_file():
            backup = backup_root / main_path.parent.name / "data.parquet"
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.is_file():
                shutil.copy2(main_path, backup)
        main_path.parent.mkdir(parents=True, exist_ok=True)
        base.to_parquet(main_path, index=False)
        written = True
    return {
        "day": main_path.parent.name,
        "added": int(len(extra)),
        "replaced": replaced,
        "written": written,
        "rows": int(len(base)),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quantdb-root", default=None)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--overlay", default="", help="daily_forward/backward union 临时根")
    ap.add_argument("--tmp-out", default="")
    ap.add_argument("--target-dataset", default="l1_factors_delisted",
                    help="独立退市因子数据集（禁止 l1_factors 上游）")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    root = Path(args.quantdb_root) if args.quantdb_root else default_quantdb_root()
    tmp_out = Path(args.tmp_out) if args.tmp_out else root / "6_ml_datasets" / "_l1_delisted_backfill"
    overlay = Path(args.overlay) if args.overlay else root / "6_ml_datasets" / "_l1_delisted_overlay"
    build_overlay(root, overlay)
    target_dataset = str(args.target_dataset or "l1_factors_delisted").strip()
    if target_dataset == "l1_factors" or "/" in target_dataset or ".." in target_dataset:
        raise SystemExit("拒绝写入上游 l1_factors；请用独立数据集名")
    target_root = root / "6_ml_datasets" / target_dataset
    backup_root = root / "6_ml_datasets" / f"_{target_dataset}_backup"
    symbols = delisted_symbols(root)
    cal = _partition_dates(root / "1_kline_data" / "daily_forward")
    start = args.start or (cal[0] if cal else "")
    end = args.end or (cal[-1] if cal else "")
    days = [d for d in cal if start <= d <= end]
    if not days:
        raise SystemExit("no target days")
    print(f"targets={len(days)} delisted_symbols={len(symbols)} apply={args.apply}")
    print(f"tmp_out={tmp_out} backup={backup_root}")

    errors: list[tuple[str, str]] = []
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(_compute_one, (d, str(overlay), str(tmp_out))) for d in days]
        done = 0
        for fut in as_completed(futs):
            day, n, err = fut.result()
            done += 1
            if err:
                errors.append((day, err))
                print(f"[{done}/{len(days)}] {day} FAILED {err}")
            elif done % 20 == 0:
                print(f"[{done}/{len(days)}] {day} rows={n}")

    merged = []
    for day in days:
        p = tmp_out / f"dt={day}" / "data.parquet"
        if not p.is_file():
            continue
        merged.append(merge_day(
            target_root / f"dt={day}" / "data.parquet",
            p, symbols, backup_root=backup_root, apply=args.apply,
        ))
    total_added = sum(x["added"] for x in merged)
    total_replaced = sum(x["replaced"] for x in merged)
    print(f"done: days={len(days)} computed_errors={len(errors)} merged_days={len(merged)} "
          f"added={total_added} replaced={total_replaced} written={args.apply}")
    if errors:
        print("errors sample:", errors[:5])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
