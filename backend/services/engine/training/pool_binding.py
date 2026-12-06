"""训练编排器 - 全局股票池解析（P3）。

训练容器**没有 DB 访问**，所以「pool_id → 成分代码」的解析必须在编排器侧
（有 DB 的一侧）完成，再随 `config.yaml` 传进容器。

本地 Docker 与远端 SSH 两个编排器共用本模块，避免各自实现一份。
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def resolve_training_pool(payload: dict[str, Any] | None) -> dict[str, Any]:
    """把 payload 里的 `pool_id` 解析成 `DataCfg` 的池字段。

    返回可直接 `**` 展开进 `DataCfg(...)` 的 dict；未指定池时返回 `{}`
    （保持旧行为：全市场训练）。

    严格语义：池解析为空时抛 `RuntimeError`，拒绝提交训练 ——
    否则会训出一个「以为是池内、实际是全市场」的模型。
    """
    data = payload or {}
    pool_ref = str(data.get("pool_id") or "").strip()
    if not pool_ref:
        return {}

    _pit_modes = {
        "pool:all_a_pit": "all_a",
        "all_a_pit": "all_a",
        "pool:liquid_a_pit": "liquid_a",
        "liquid_a_pit": "liquid_a",
    }
    # 因子库覆盖宇宙：fused189 只覆盖 3,277 只，全A PIT 覆盖率仅 72.5%，
    # 会被训练端 80% 覆盖率硬闸拒绝。这个池把期望分母限制在 fused189
    # 实际覆盖的代码上（覆盖率 100%），仍是 PIT all_a 口径，不是全市场。
    _pit_forced = {
        "pool:fused189_pit": (
            "all_a",
            "5_technical_derived/pit_universe/pit_universe_fused189.parquet",
        ),
    }
    _forced = _pit_forced.get(pool_ref)
    _pit_mode = _forced[0] if _forced else _pit_modes.get(pool_ref)
    if _pit_mode:
        import duckdb

        quantdb_dir = (
            str(data.get("quantdb_dir") or "").strip()
            or os.getenv("QM_QUANTDB_DATA_DIR")
            or "/data/quantdb"
        )
        _pit_default = "5_technical_derived/pit_universe/pit_universe.parquet"
        if _forced:
            _pit_rel = _forced[1]
        else:
            _raw_pit = str(data.get("pit_universe_path") or "").strip()
            if _raw_pit:
                _raw_path = Path(_raw_pit)
                if _raw_path.is_absolute():
                    try:
                        _pit_rel = str(_raw_path.relative_to(Path(quantdb_dir)))
                    except ValueError as exc:
                        raise RuntimeError(
                            f"pit_universe_path 必须在 quantdb_dir({quantdb_dir}) 下: {_raw_pit}"
                        ) from exc
                else:
                    _pit_rel = _raw_pit
            else:
                _pit_rel = _pit_default
        path = str(Path(quantdb_dir) / _pit_rel)
        if not Path(path).is_file():
            raise RuntimeError(
                f"PIT universe 不存在: {path}；先运行 backend/scripts/build_pit_universe.py"
            )
        with duckdb.connect() as con:
            symbols = [
                str(row[0])
                for row in con.execute(
                    "SELECT DISTINCT symbol FROM read_parquet(?) ORDER BY symbol", [path]
                ).fetchall()
            ]
            _rows = con.execute("SELECT count(*) FROM read_parquet(?)", [path]).fetchone()[0]
        if not symbols:
            raise RuntimeError(f"PIT universe 为空: {path}")
        checksum = hashlib.sha256("\n".join(symbols).encode()).hexdigest()
        logger.info(
            "训练池解析为 PIT universe: mode=%s symbols=%d rows=%s checksum=%s",
            _pit_mode, len(symbols), _rows, checksum[:12],
        )
        return {
            "pool_id": pool_ref,
            "pool_symbols": symbols,
            "pool_checksum": checksum,
            # 训练容器挂载点与 API 容器不同（/tmp/quantdb_data 等），
            # 只传相对 quantdb_dir 的路径，由 loader 在容器内解析。
            "pit_universe_path": _pit_rel,
            "pit_universe_mode": _pit_mode,
        }

    from backend.shared.stock_pool.resolver import resolve_pool_sync

    tenant_id = str(data.get("tenant_id") or "").strip() or None
    user_id = str(data.get("user_id") or "").strip() or None

    snapshot = resolve_pool_sync(
        pool_ref, tenant_id=tenant_id, user_id=user_id, strict=True
    )

    base = {
        "pool_id": pool_ref,
        "pool_symbols": None,
        "pool_checksum": snapshot.checksum,
    }

    if snapshot.unfiltered:
        logger.info(
            "训练池解析为不过滤（等价全市场）: pool_id=%s", pool_ref
        )
        return base

    if snapshot.is_empty:
        reason = "; ".join(snapshot.warnings) or "池成分为空"
        raise RuntimeError(
            f"训练任务指定的股票池 {pool_ref} 解析为空池，拒绝提交：{reason}"
        )

    logger.info(
        "训练池解析完成: pool_id=%s code=%s symbols=%d checksum=%s",
        pool_ref,
        snapshot.code,
        len(snapshot.symbols),
        snapshot.checksum,
    )
    base["pool_symbols"] = list(snapshot.symbols)
    return base
