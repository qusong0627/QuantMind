#!/usr/bin/env python3
"""把「已恢复代码」的 rd_ 列补进 fused* 最新分区（过渡补丁，容器内运行）。

背景（2026-12-03）：系统盘故障后的重建把 ``rd_agent_factors`` 表清空了（0 行），
``rd_mined_materialize --refresh-*`` 的候选因此为 0，rd_mined 不再按日延伸；
fused* 的 04:30 缺口补齐只能给这些列写 NaN，推理前置检查随即以「整列为空」
拦截。本地可从 RD-Agent 会话产物（``factor.py`` / ``__session__`` pickle）按
``code_fp`` 精确恢复 128 个已物化因子中的 73 个，本脚本用**同一份代码 + 同一条
尾窗数据面**重算这些列，只填 fused 分区里**整列为空**的列，不覆盖来源库
已经产出的值。

这不是重新定义因子：代码与 manifest 的 ``code_fp`` 逐字校验；写入前用上一个
分区的存量值做 corr/覆盖校验（低于 0.999/0.90 拒绝写入）。等
``rd_agent_factors`` 从备份恢复后，删除本脚本与对应 cron 即可，fused 补齐会
自然恢复为源库直读。

用法（容器内）::

    python backend/scripts/patch_fused_recovered_rd.py --dataset /data/quantcustom/6_ml_datasets/fused189
    ... --dry-run
    ... --date 20261202          # 显式补某一天（默认最新分区）
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import shutil
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from backend.scripts import rd_mined_materialize as materializer
from backend.shared.factor_identity import code_fingerprint
from backend.shared.stock_utils import StockCodeUtil

LOG = logging.getLogger("patch_fused_recovered_rd")

DEFAULT_REGISTRY = Path(
    "/data/quantcustom/6_ml_datasets/rd_mined/_recovered_code/_recovered_manifest.json"
)
MIN_CORR = 0.999
MIN_COVERAGE = 0.90


def _load_registry(path: Path) -> dict[str, dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("entries") or []
    out: dict[str, dict] = {}
    for entry in entries:
        column = str(entry.get("column") or "")
        code_file = path.parent / str(entry.get("file") or "")
        if not column or not code_file.is_file():
            continue
        code = code_file.read_text(encoding="utf-8")
        if code_fingerprint(code) != str(entry.get("code_fp") or ""):
            LOG.error("跳过 %s：恢复代码的 code_fp 与清单不一致", column)
            continue
        out[column] = {**entry, "code": code}
    return out


def _partition_days(dataset: Path) -> list[str]:
    return sorted(
        p.name[3:]
        for p in dataset.glob("dt=*")
        if p.is_dir() and (p / "data.parquet").is_file()
    )


def _read(frame_path: Path, columns: list[str] | None = None) -> pd.DataFrame:
    return pd.read_parquet(frame_path, columns=columns, engine="pyarrow")


def _day_values(values: pd.Series, day: str) -> pd.Series:
    iso_day = (
        f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 and day.isdigit() else day
    )
    part = values[values.index.get_level_values(0) == iso_day]
    return pd.Series(
        part.to_numpy(),
        index=[StockCodeUtil.to_suffix(str(s)) for _, s in part.index],
        name=day,
    )


def _validate(
    computed: pd.Series, stored: pd.DataFrame, column: str
) -> tuple[float | None, float]:
    merged = stored[["symbol", column]].merge(
        computed.rename("calc"), left_on="symbol", right_index=True, how="inner"
    )
    both = merged.dropna(subset=[column, "calc"])
    denominator = max(1, int(stored[column].notna().sum()))
    coverage = len(both) / denominator
    corr = both[column].corr(both["calc"]) if len(both) >= 2 else None
    return corr, coverage


def patch_dataset(
    dataset: Path,
    registry: dict[str, dict],
    *,
    target_day: str | None = None,
    dry_run: bool = False,
) -> dict:
    days = _partition_days(dataset)
    if not days:
        return {"dataset": str(dataset), "status": "no_partitions"}
    day = target_day or days[-1]
    if day not in days:
        return {"dataset": str(dataset), "status": "target_missing", "day": day}
    part = dataset / f"dt={day}" / "data.parquet"
    frame = _read(part)
    candidates = [
        column
        for column in registry
        if column in frame.columns and not frame[column].notna().any()
    ]
    if not candidates:
        return {"dataset": str(dataset), "status": "nothing_to_fill", "day": day}

    prev_days = [d for d in days if d < day]
    prev_day = prev_days[-1] if prev_days else None
    prev_frame = (
        _read(dataset / f"dt={prev_day}" / "data.parquet", ["symbol", *candidates])
        if prev_day
        else pd.DataFrame(columns=["symbol", *candidates])
    )

    face = materializer._resolve_tail_h5(
        date.fromisoformat(f"{day[:4]}-{day[4:6]}-{day[6:]}")
    )
    LOG.info("数据面 %s；目标 %s；待补 %d 列", face, day, len(candidates))

    filled: dict[str, int] = {}
    rejected: dict[str, str] = {}
    for column in candidates:
        entry = registry[column]
        try:
            values = materializer._compute_factor_values(
                {"factor_code": entry["code"], "factor_name": entry.get("factor_name")},
                face,
                timeout=3600,
            )
        except Exception as exc:  # noqa: BLE001 - 单列失败隔离
            LOG.exception("%s 计算失败：%s", column, exc)
            rejected[column] = f"compute_failed: {exc}"
            continue
        if (
            prev_day
            and column in prev_frame.columns
            and prev_frame[column].notna().any()
        ):
            corr, coverage = _validate(
                _day_values(values, prev_day), prev_frame, column
            )
            LOG.info(
                "%s 历史校验（%s）：覆盖=%.3f corr=%s",
                column,
                prev_day,
                coverage,
                "n/a" if corr is None else f"{corr:.6f}",
            )
            # 常量序列的 corr 是 NaN（numpy invalid divide）——NaN 必须判失败，
            # 否则 `nan < MIN_CORR` 为 False 会让「算错成常数」的列蒙混过关。
            corr_ok = corr is not None and math.isfinite(corr) and corr >= MIN_CORR
            if coverage < MIN_COVERAGE or not corr_ok:
                rejected[column] = f"validation_failed cov={coverage:.3f} corr={corr}"
                continue
        target = _day_values(values, day)
        if target.empty:
            rejected[column] = "no_values_on_target_day"
            continue
        if dry_run:
            filled[column] = int(target.notna().sum())
            continue
        frame[column] = frame["symbol"].map(target).astype("float64")
        filled[column] = int(frame[column].notna().sum())

    if filled and not dry_run:
        backup = part.with_name(part.name + f".bak-{day}")
        if not backup.exists():
            shutil.copy2(part, backup)
        tmp = part.with_name(".data.parquet.tmp")
        frame.to_parquet(tmp, index=False, engine="pyarrow")
        tmp.replace(part)

    return {
        "dataset": str(dataset),
        "status": "patched"
        if filled and not dry_run
        else ("dry_run" if dry_run else "no_fill"),
        "day": day,
        "filled": filled,
        "rejected": rejected,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fused* 已恢复 rd_ 列过渡补丁")
    parser.add_argument(
        "--dataset",
        action="append",
        default=None,
        help="fused 数据集目录（可多次；缺省扫描 $QM_QUANTCUSTOM_DATA_DIR/6_ml_datasets/fused*）",
    )
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    parser.add_argument("--date", default=None, help="目标分区 YYYYMMDD（默认最新）")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
    )

    registry = _load_registry(Path(args.registry))
    if not registry:
        LOG.error("恢复代码清单为空：%s", args.registry)
        return 2
    datasets = (
        [Path(p) for p in args.dataset]
        if args.dataset
        else sorted(Path("/data/quantcustom/6_ml_datasets").glob("fused*"))
    )
    results = [
        patch_dataset(dataset, registry, target_day=args.date, dry_run=args.dry_run)
        for dataset in datasets
        if dataset.is_dir()
    ]
    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    return 0 if all(r.get("status") != "error" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
