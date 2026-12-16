"""任务级 RD-Agent 输入适配。每个挖掘任务在独立 Python 子进程运行。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from backend.shared.stock_utils import StockCodeUtil


def resolve_symbols(universe: str) -> list[str] | None:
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
            tenant_id=os.getenv("QM_FACTOR_TENANT_ID"),
            user_id=os.getenv("QM_FACTOR_USER_ID"),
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

    frame = pd.read_parquet(full, engine="pyarrow", filters=filters or None)
    if frame.empty:
        raise ValueError(f"股票池 {universe} 在挖掘区间内无可用行情")
    instruments = frame.index.get_level_values("instrument")
    selected = instruments.unique()
    if excluded:
        frame = frame.drop(columns=list(excluded), errors="ignore")
    if filters or excluded:
        _replace_panel(frame, full)
    # 不能直接过滤共享的前 50 只，非全市场股票池可能与该样本没有交集。
    _replace_panel(frame[instruments.isin(selected[:50])], debug)
    return sorted(StockCodeUtil.to_qlib(s) for s in selected) if symbols else "all_a"


def describe_panel(path: Path, variable_list=None) -> str:
    """只读 Parquet 元数据，避免在创建 Scenario 时重复加载整张面板。"""
    schema = pq.read_schema(path)
    columns = {
        f.name: str(f.type) for f in schema if f.name not in ("datetime", "instrument")
    }
    if not {"datetime", "instrument"}.issubset(schema.names) or not columns:
        raise ValueError(f"因子面板缺少双层索引或数据列: {path.name}")
    fields = ", ".join(
        f"{c}: {columns[c]}" for c in variable_list or columns if c in columns
    )
    return (
        f"# {path.name}\n\n## File Type\nParquet\n\n"
        f"Read with pd.read_parquet('{path.name}'). "
        "The index is a MultiIndex (datetime, instrument). "
        "Keep the original index and column names including the $ prefix.\n"
        f"## Columns\n{fields}\n"
    )


def configure_rdagent(utils, workspace_cls, market: str | list[str] | None) -> None:
    """兼容已安装的 RD-Agent，只改本任务进程和工作区副本，不写 site-packages。"""
    if not getattr(utils.get_file_desc, "_qm_parquet", False):
        original_desc = utils.get_file_desc

        def describe(p, variable_list=None):
            if Path(p).suffix == ".parquet":
                return describe_panel(Path(p), variable_list)
            return original_desc(p, variable_list or [])

        describe._qm_parquet = True
        utils.get_file_desc = describe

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
