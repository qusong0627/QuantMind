#!/usr/bin/env python3
"""把 2016 前 staging 分区「增量提升」进正式因子库目录。

约束（用户口径）：**2016+ 现有数据绝不动**。本脚本因此只做两件事：

1. 预检：staging 分区必须全部落在 ``[--start, --end]`` 内；目标目录在该区间内
   不得已有同名分区（有则拒绝，除非 ``--allow-overlap`` 显式覆盖单日）；
2. 复制：逐分区 ``data.parquet`` 先写 ``.tmp`` 再原子替换，最后落
   ``_promote_manifest.json``（记录来源/区间/分区数/时间戳）。

默认 dry-run，``--apply`` 才写。

用法::

    python -m backend.scripts.factor_materialize.promote_staging \\
        --staging /data/quantdb_backfill/staging/factor1300 \\
        --target /data/quantdb/6_ml_datasets/factor1300 \\
        --start 20100104 --end 20151231
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import time
from pathlib import Path

import pyarrow.parquet as pq

log = logging.getLogger("promote")


def list_parts(root: Path) -> list[str]:
    return sorted(p.name[3:] for p in root.glob("dt=*") if (p / "data.parquet").exists())


def main() -> None:
    ap = argparse.ArgumentParser(description="staging 分区提升进正式因子库")
    ap.add_argument("--staging", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--start", default="20100101")
    ap.add_argument("--end", default="20151231")
    ap.add_argument("--allow-overlap", action="store_true", help="允许覆盖目标同区间已有分区")
    ap.add_argument("--apply", action="store_true", help="实际写盘（默认 dry-run）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    staging, target = Path(args.staging), Path(args.target)
    if not staging.is_dir():
        raise SystemExit(f"staging 不存在：{staging}")

    parts = list_parts(staging)
    if not parts:
        raise SystemExit(f"staging 没有 dt=*/data.parquet：{staging}")
    outside = [p for p in parts if not (args.start <= p <= args.end)]
    if outside:
        raise SystemExit(f"{len(outside)} 个分区越界（{outside[:3]}…），拒绝")
    existing = [p for p in list_parts(target) if args.start <= p <= args.end] if target.exists() else []
    if existing and not args.allow_overlap:
        raise SystemExit(f"目标在区间内已有 {len(existing)} 个分区（如 {existing[:3]}），拒绝")
    overlap = set(parts) & set(existing)

    bad = []
    for p in parts:
        path = staging / f"dt={p}" / "data.parquet"
        try:
            pq.read_schema(path)
        except Exception as exc:  # noqa: BLE001
            bad.append((p, str(exc)[:60]))
    if bad:
        raise SystemExit(f"{len(bad)} 个分区不可读：{bad[:3]}")

    log.info("staging %d 分区 %s ~ %s；目标已有同区间 %d（覆盖 %d）；dry-run=%s",
             len(parts), parts[0], parts[-1], len(existing), len(overlap), not args.apply)
    if not args.apply:
        return

    target.mkdir(parents=True, exist_ok=True)
    written = 0
    for p in parts:
        src = staging / f"dt={p}" / "data.parquet"
        dst_dir = target / f"dt={p}"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / "data.parquet"
        tmp = dst.with_suffix(".parquet.tmp")
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
        written += 1
        if written % 200 == 0:
            log.info("%d/%d", written, len(parts))

    manifest = {
        "staging": str(staging),
        "target": str(target),
        "start": args.start,
        "end": args.end,
        "partitions": written,
        "overwritten": sorted(overlap),
        "ts": time.strftime("%F %T"),
    }
    (target / "_promote_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("完成：%d 个分区 → %s", written, target)


if __name__ == "__main__":
    main()
