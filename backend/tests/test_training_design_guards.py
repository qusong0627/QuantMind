"""Regression guards for training-time leakage and target semantics.

These assertions intentionally inspect the container entrypoint as source: importing
``train.py`` requires optional GPU/runtime dependencies that are unavailable in the
unit-test image.
"""
from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TRAIN_SCRIPT = ROOT / "docker" / "training" / "train.py"
TRAINING_UTILS = ROOT / "backend" / "services" / "api" / "routers" / "admin" / "admin_training_utils.py"


def test_classification_keeps_binary_labels_and_uses_classification_objectives() -> None:
    train_source = TRAIN_SCRIPT.read_text(encoding="utf-8")
    loading_source = (ROOT / "docker" / "training" / "data" / "loading.py").read_text(
        encoding="utf-8"
    )
    gbdt_source = (
        ROOT / "docker" / "training" / "model_trainers" / "trainers_gbdt.py"
    ).read_text(encoding="utf-8")

    # 分类标签在 loading 二值化；截面 rank 只对回归分支执行（2026-11 拆包后位置）
    assert 'if _target_mode == "classification":' in loading_source
    assert "from preprocessing import binarize_labels" in loading_source
    assert 'if _target_mode != "classification":' in loading_source
    assert "cross_sectional_label_transform" in loading_source
    # 分类 objective 覆盖在 GBDT 训练器
    assert 'params["objective"] = "binary"' in gbdt_source
    assert 'params["objective"] = "binary:logistic"' in gbdt_source
    assert 'params["loss_function"] = "Logloss"' in gbdt_source
    assert "**_target_metadata(cfg)" in train_source


def test_factor_selection_uses_only_the_training_segment() -> None:
    source = TRAIN_SCRIPT.read_text(encoding="utf-8")

    assert "selection_train_df, _, _ = _split_data(df, cfg)" in source
    assert "selection_train_df, valid_features, label_col=\"label\"" in source


def test_labels_and_split_gap_share_t_plus_one_execution_convention() -> None:
    source = TRAIN_SCRIPT.read_text(encoding="utf-8")
    utils_source = TRAINING_UTILS.read_text(encoding="utf-8")
    # P2 拆包：口径常量与用法已迁入 data/ 包，main 的 metadata 落点仍在 train.py
    splits_source = (ROOT / "docker" / "training" / "data" / "splits.py").read_text(encoding="utf-8")
    loading_source = (ROOT / "docker" / "training" / "data" / "loading.py").read_text(encoding="utf-8")

    assert "_EXECUTION_LAG_DAYS = 1" in splits_source
    assert "shift(-(_horizon + _EXECUTION_LAG_DAYS))" in loading_source
    assert "_embargo_days = _horizon + _EXECUTION_LAG_DAYS" in splits_source
    assert '"execution_lag_days": _EXECUTION_LAG_DAYS' in source
    # 单目标口径：split gap = target_horizon_days + T+1 执行滞后（W2 起单一 target）
    assert (
        'gap_days = int(normalized.get("target_horizon_days") or 1) + 1'
        in utils_source
    )


def test_training_entrypoint_main_has_no_undefined_globals() -> None:
    """main() 里引用未定义的名字会在训练末尾才炸，整单被判 failed。

    2026-12-06 ALSTM 重训跑到评估完成后在 main() 崩了 ``NameError:
    name '_prep_before_split' is not defined``：该变量只在 train_model /
    train_multi_models / train_stacking 内部定义，而种子稳定性审计的调用点
    在 main()。训练、预测、评估全部完成，模型却没注册，任务被判 failed。
    symtable 静态扫描 main() 的全局引用——不在模块级符号表里的名字就是
    运行时 NameError 候选（builtins 除外）。
    """
    import builtins
    import symtable

    source = TRAIN_SCRIPT.read_text(encoding="utf-8")
    top = symtable.symtable(source, str(TRAIN_SCRIPT), "exec")
    main_sym = next(sym for sym in top.get_children() if sym.get_name() == "main")
    globals_used = {sym.get_name() for sym in main_sym.get_symbols() if sym.is_global()}
    module_names = {sym.get_name() for sym in top.get_symbols()}
    undefined = sorted(
        globals_used - module_names - set(dir(builtins)) - {"__file__", "__name__"}
    )
    assert undefined == [], f"main() 引用了未定义的名字: {undefined}"
