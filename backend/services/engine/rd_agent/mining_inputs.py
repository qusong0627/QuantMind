"""任务级 RD-Agent 输入适配。每个挖掘任务在独立 Python 子进程运行。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pandas as pd

from backend.shared.stock_utils import StockCodeUtil


def resolve_symbols(
    universe: str, *, user_id: str | None = None, tenant_id: str | None = None
) -> list[str] | None:
    """优先使用任务快照。解析失败不能将用户选定的池扩大为全市场。"""
    from backend.shared.stock_pool.builtins import get_builtin

    if "QM_MINING_SYMBOLS" in os.environ:
        symbols = json.loads(os.environ["QM_MINING_SYMBOLS"])
    elif universe == "all_a":
        return None
    elif get_builtin(universe):
        from backend.services.engine.alpha_agent.factor_job_executor import (
            _resolve_builtin_universe_qlib_symbols,
        )

        symbols = _resolve_builtin_universe_qlib_symbols(universe)
    else:
        from backend.shared.stock_pool.resolver import resolve_pool_sync

        ref = (
            universe
            if universe.startswith(("pool:", "pool_id:", "list:"))
            else f"pool:{universe}"
        )
        snapshot = resolve_pool_sync(
            ref,
            tenant_id=tenant_id or os.getenv("QM_FACTOR_TENANT_ID"),
            user_id=user_id or os.getenv("QM_FACTOR_USER_ID"),
            market="CN",
            strict=True,
        )
        if snapshot.unfiltered:
            return None
        symbols = snapshot.symbols

    if not symbols or isinstance(symbols, str):
        raise ValueError(f"挖掘股票池 {universe} 无可用成分")
    result = sorted({StockCodeUtil.to_qlib(s) for s in symbols if s})
    if not result or any(not re.fullmatch(r"(sh|sz|bj)\d{6}", s) for s in result):
        raise ValueError(f"挖掘股票池 {universe} 成分代码异常")
    return result


def _replace_panel(frame: pd.DataFrame, target: Path) -> None:
    # target 可能是共享面板的硬链或软链，绝不能原地覆盖。
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".parquet.tmp")
    try:
        frame.to_parquet(tmp, index=True)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_scoped_panel(source, target, filters, excluded=()):
    """按批筛选 Parquet 行情，保留双层索引、日期顺序和预热数据。"""
    import pyarrow as pa
    import pyarrow.dataset as ds
    import pyarrow.parquet as pq

    dataset = ds.dataset(str(source), format="parquet")
    scanner = dataset.scanner(
        filter=pq.filters_to_expression(filters) if filters else None,
        batch_size=65536,
        batch_readahead=1,
        use_threads=False,
    )
    selected = {}
    writer = None
    try:
        for batch in scanner.to_batches():
            if not batch.num_rows:
                continue
            frame = batch.to_pandas().drop(columns=list(excluded), errors="ignore")
            selected.update(dict.fromkeys(frame.index.unique("instrument")))
            table = pa.Table.from_pandas(frame, preserve_index=True)
            if writer is None:
                writer = pq.ParquetWriter(
                    target,
                    table.schema,
                    compression="zstd",
                    use_dictionary=["instrument", "datetime"],
                )
            writer.write_table(table)
    finally:
        if writer is not None:
            writer.close()
    if not selected:
        raise ValueError("所选股票池在指定区间内无可用行情")
    return list(selected)


def scope_panel(full: Path, debug: Path, universe: str) -> str | list[str]:
    """全量、调试、Qlib 回测和 IC 共用同一股票池及任务时间范围。"""
    from .mining_datasets import ENRICH_BY_DATASET, resolve_datasets

    symbols = resolve_symbols(universe)
    datasets = resolve_datasets(json.loads(os.getenv("QM_MINING_DATASETS", "[]")))
    excluded = {
        f"${column}"
        for key in ("features_daily", "l1_factors")
        if key not in datasets
        for column in ENRICH_BY_DATASET[key].values()
    }
    start = os.getenv("QM_MINING_WINDOW_START")
    filters = []
    if symbols:
        filters.append(("instrument", "in", symbols + [s.upper() for s in symbols]))
    if start:
        filters.extend(
            [
                ("datetime", ">=", pd.Timestamp(start)),
                ("datetime", "<=", pd.Timestamp(os.environ["QLIB_FACTOR_TEST_END"])),
            ]
        )
    if not filters and not excluded and debug.is_file():
        return "all_a"

    tmp = full.with_suffix(".parquet.tmp")
    try:
        selected = write_scoped_panel(full, tmp, filters, excluded)
        os.replace(tmp, full)
    finally:
        tmp.unlink(missing_ok=True)
    # 不能直接过滤共享调试样本，所选股票池可能与该样本没有交集。
    _replace_panel(
        pd.read_parquet(full, filters=[("instrument", "in", selected[:50])]), debug
    )
    return sorted(StockCodeUtil.to_qlib(s) for s in selected) if symbols else "all_a"


def configure_rdagent(workspace_cls, market: str | list[str] | None) -> None:
    """仅改本任务的工作区模板副本。"""
    workspace_cls._qm_market = market
    if getattr(workspace_cls.inject_code_from_folder, "_qm_scoped", False):
        return
    original_inject = workspace_cls.inject_code_from_folder

    def inject(self, folder_path):
        original_inject(self, folder_path)
        if Path(folder_path).name != "factor_template" or self._qm_market is None:
            return
        for name, content in self.file_dict.items():
            if not name.endswith(".yaml"):
                continue
            # qrun 会再次用 Jinja 渲染模板，股票代码只能来自已校验的列表。
            updated, count = re.subn(
                r"(?m)^market:\s*&market[^\n]*",
                "market: &market " + json.dumps(self._qm_market),
                content,
            )
            if count != 1:
                raise ValueError(f"RD-Agent 股票池模板不兼容: {name}")
            self.inject_files(**{name: updated})

    inject._qm_scoped = True
    workspace_cls.inject_code_from_folder = inject
