#!/usr/bin/env python3
"""staging 回填产物的接缝体检（schema + 覆盖 + 分布）。

判据（默认阈值，可用参数覆盖）：

* **schema**：staging 分区列集必须等于官方最新分区列集（缺列/多列直接失败）；
* **覆盖**：同名列非空率比值中位数 ≥ ``--min-coverage-ratio``（默认 0.8）；
* **分布**：|median| 比值在 [1/``--median-ratio``, ``--median-ratio``] 之外的比例
  ≤ ``--max-outlier-frac``（默认 0.15；rank 类因子 median 近 0，天然噪声大）。

用法::

    python -m backend.scripts.factor_materialize.verify_staging \\
        --staging /data/quantdb_backfill/staging/alpha_library \\
        --official /data/quantdb/6_ml_datasets/alpha_library \\
        --left 20151231 --right 20160630
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

log = logging.getLogger("verify_staging")


def latest_part(root: Path) -> str | None:
    parts = sorted(p.name[3:] for p in root.glob("dt=*") if (p / "data.parquet").is_file())
    return parts[-1] if parts else None


def main() -> None:
    ap = argparse.ArgumentParser(description="staging 接缝体检")
    ap.add_argument("--staging", required=True)
    ap.add_argument("--official", required=True)
    ap.add_argument("--left", default="20151231", help="staging 侧日期")
    ap.add_argument("--right", default="", help="官方侧日期（默认官方最新分区）")
    ap.add_argument("--min-coverage-ratio", type=float, default=0.8)
    ap.add_argument("--median-ratio", type=float, default=10.0)
    ap.add_argument("--max-outlier-frac", type=float, default=0.15)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    staging, official = Path(args.staging), Path(args.official)
    right = args.right or latest_part(official)
    left_p = staging / f"dt={args.left}" / "data.parquet"
    right_p = official / f"dt={right}" / "data.parquet"
    if not left_p.is_file() or not right_p.is_file():
        raise SystemExit(f"分区缺失：{left_p} / {right_p}")

    cols_l = pq.read_schema(left_p).names
    cols_r = pq.read_schema(right_p).names
    extra = [c for c in cols_l if c not in cols_r]
    missing = [c for c in cols_r if c not in cols_l]
    log.info("schema：staging %d 列 / 官方 %d 列 / 多 %d 缺 %d",
             len(cols_l), len(cols_r), len(extra), len(missing))
    if extra or missing:
        log.error("schema 不一致：多 %s 缺 %s", extra[:8], missing[:8])
        raise SystemExit(1)

    keep = [c for c in cols_l if c not in ("symbol", "time", "date")]
    a = pd.read_parquet(left_p, columns=["symbol", *keep])
    b = pd.read_parquet(right_p, columns=["symbol", *keep])
    common_cols = [c for c in keep if c in b.columns]
    na = a[common_cols].notna().mean()
    nb = b[common_cols].notna().mean()
    both = (na > 0.05) & (nb > 0.05)
    cov_ratio = (na[both] / nb[both]).median() if both.any() else float("nan")

    ma = a[common_cols].median(numeric_only=True)
    mb = b[common_cols].median(numeric_only=True)
    j = pd.DataFrame({"ma": ma, "mb": mb})[both]
    ratio = (j["ma"].abs() + 1e-9) / (j["mb"].abs() + 1e-9)
    outlier = ((ratio > args.median_ratio) | (ratio < 1 / args.median_ratio)).mean()

    log.info("覆盖比值中位 %.3f（判据 ≥ %.2f），中位比值离群占比 %.3f（判据 ≤ %.2f）",
             float(cov_ratio), args.min_coverage_ratio, float(outlier), args.max_outlier_frac)
    ok = (cov_ratio >= args.min_coverage_ratio) and (outlier <= args.max_outlier_frac)
    log.info("结论：%s", "PASS" if ok else "FAIL")
    raise SystemExit(0 if ok else 2)


if __name__ == "__main__":
    main()
