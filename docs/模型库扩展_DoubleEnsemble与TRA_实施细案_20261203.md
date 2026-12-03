# 模型库扩展：DoubleEnsemble（P0）与 TRA（P1）实施细案

| 项 | 值 |
|---|---|
| 文档版本 | v1.0（规划，待实施） |
| 日期 | 2026-12-03 |
| 状态 | 待实施；P0 已做可行性 spike，P1 需先过 go/no-go 闸门 |
| 范围 | 训练模型能力矩阵、训练容器、config.yaml 契约、模型元数据、推理模板、前端训练页 |
| 不在范围 | PipelineTS 的 24 个时序模型、图模型（GATs/HIST/IGMTF）、ONNX 实时推理、自动晋升 |
| 关联 | `backend/shared/training/`、`docker/training/`、`backend/services/engine/inference/`、`electron/src/pages/training/` |
| 验收口径 | 契约单源、失败显式失败、训练/推理逐值可复现、旧 13 模型零回归 |

---

## 0. 结论摘要

1. **Qlib 的 23 个模型是截面选股模型库**，与 QuantMind 的 target/eval/portfolio 口径直接对口；**PipelineTS 的 24 个是单序列/多变量路径预测**，属于另一条产品线，不在本方案内。
2. 容器内 Qlib 0.9.7 **已带完整 contrib zoo**（`double_ensemble`、`pytorch_tra`、`pytorch_gats`、`pytorch_hist`、`pytorch_igmtf`、`pytorch_tcts`、`pytorch_add`、`pytorch_sandwich`、`pytorch_sfm`、`pytorch_krnn`、`pytorch_adarnn`、`pytorch_localformer` 等），当前训练能力矩阵只注册了 **13 个**。差距是“没接”，不是“没装”。
3. **P0 只接 DoubleEnsemble**，推荐 **Hybrid 方案**：训练用 Qlib 官方 `DEnsembleModel` + `DatasetH`（算法零重写），训练结束后导出平台原生 `DEnsemblePredictor`（LightGBM 子模型 + 子特征 + 子权重）供推理使用，**推理端不引入 DatasetH**。
4. **P1 TRA 先做 2 天 spike**（`TRAModel` 的 DatasetH 训练/推理/持久化/显存与耗时），通过才排期；不通过就明确不做，不留下半成品入口。
5. 动手前先做 **Phase 0 契约收口**：当前 `schemas.ModelType` 里已经有 `tra`/`hist`，但 `ALLOWED_MODEL_TYPES` / 能力矩阵没有——这是既存漂移，新增模型前必须先把“模型类型唯一事实源”补齐。

---

## 1. 背景与定位

### 1.1 两套模型清单的分层

| 维度 | Qlib zoo（23） | PipelineTS（24） |
|---|---|---|
| 输入 | 截面面板 `(date × symbol)` | 单标的/多变量时间序列 |
| 输出 | 横截面相对吸引力（排序） | 未来价格/路径 |
| 对应问题 | What to buy | When / What price |
| 与 QuantMind 的关系 | 直接对口（T+N rank、TopN 组合、截面 IC） | 仅在做“指数/ETF 择时、仓位路径”产品时相关 |
| 本方案 | P0/P1 选择性接入 | 不接；另立产品线再评估 |

### 1.2 现状事实（2026-12-03 核对）

- 容器内 `qlib 0.9.7`；`qlib.contrib.model` 下已安装完整 zoo。
- 平台可训练模型 **13 个**（`backend/shared/training/capabilities.py`）：
  `lightgbm / xgboost / catboost / linear / random_forest / mlp / gru / lstm / alstm / transformer / tcn / tabnet / nativetft`
- 模型类型的多处登记点（必须同步）：
  - `backend/shared/training/capabilities.py`：`ALL_MODEL_TYPES`、`MODEL_CAPABILITIES`、`MODEL_PARAMS_FIELD`、`MODEL_FRAMEWORK`、`RANK_OBJECTIVES`
  - `backend/shared/training/schemas.py`：`ModelType` Literal、`ModelCfg`
  - `backend/shared/training/request.py`：`ALLOWED_MODEL_TYPES`
  - `backend/shared/training/per_model.py`：`REQUEST_MODELS`（由 `MODEL_PARAMS_FIELD` 自动生成）
  - `backend/shared/model_algorithm_meta.py`：`ALGO_CLASS_NAMES`、`ALGO_FRAMEWORKS`、`SEQUENCE_TYPES`
  - `docker/training/model_trainers/registry.py` / `trainers_*.py` / `train.py`
  - `backend/services/engine/inference/model_loader.py`、`templates/inference_parquet.py`
  - `electron/src/pages/training/trainingUtils.tsx` 的 `MODEL_TYPE_OPTIONS`
  - `electron/src/pages/ModelRegistryPage.tsx` 的 `MODEL_TYPE_FILTER_ORDER`
- **既存漂移（Phase 0 必修）**：`schemas.ModelType` 已包含 `tra`/`hist`，但 `request.ALLOWED_MODEL_TYPES` 与能力矩阵没有这两个类型。现在提交 `tra` 会在 API 422，而 config 层又“认识”它，属于两套口径。
- 训练链路：
  `提交 API → request/capabilities 校验 → ModelCfg/TrainingConfig → config.yaml → train.py → MODEL_REGISTRY → trainers_* → metadata.json/result.json → 模型注册表`
- 推理链路：
  `model_loader.py / inference_parquet.py` 按 `model_file` 后缀与 `model_class_name` 分派；`.pkl` 当前按 sklearn 语义调用 `predict(X)`；`.pth` 走 Qlib DL 类名映射。
- 实时推理（`realtime_service.py`）只支持 ONNX 导出：`lightgbm / xgboost / sklearn / catboost`。**DoubleEnsemble/TRA 不在实时面支持范围**，必须显式拒绝而不是静默失败。

---

## 2. 方案对比与决策

| 方案 | 做法 | 算法保真 | 代码面 | 推理风险 | 可解锁 |
|---|---|---|---|---|---|
| A 原生移植 | 用现有 LightGBM 路径重写 DoubleEnsemble 的 SR/FS/子模型 | 中（需逐值对拍） | 中（~300 行） | 低 | 仅 DoubleEnsemble |
| B 全量 DatasetH | 训练 + 推理都走 Qlib `DatasetH` | 高 | 大（训练/推理/多模型/元数据） | 高（推理要重建 handler） | DoubleEnsemble + TRA + 图模型 |
| **C Hybrid（推荐 P0）** | **训练用 `DatasetH` + 官方 `DEnsembleModel`；导出原生 predictor 供推理** | **高** | **中** | **低** | **DoubleEnsemble（+未来同构 GBDT 集成）** |
| D 只做 TRA | 直接上 TRA | 高 | 大 | 高 | TRA |

### 2.1 已完成的可行性 spike（2026-12-03，容器内实测）

1. `StaticDataLoader(config=df)` + `DataHandlerLP(processors=[])` + `DatasetH` 可以承载 `(datetime, instrument)` MultiIndex、`("feature"/"label", col)` 列；`instruments` 必须传具体代码列表（传 `"all"` 会 `KeyError`）。
2. `DEnsembleModel(base_model="gbm", num_models=2, enable_sr=True, enable_fs=False, decay=0.5, epochs=10)` 在合成面板上 **fit + predict 成功**；`enable_sr=True` 时 **`decay` 不能为 None**（Qlib 0.9.7 的 `sample_reweight` 会 `None**k` 报错）。
3. 训练完成后用 **全新的 DatasetH**（只有预测日数据）调用 `model.predict()` 成功，说明推理端可以用“单日 DatasetH”构造，不需要历史窗口（DoubleEnsemble 是截面模型）。
4. `DEnsembleModel.__init__` 的 `**kwargs` 直接并入 LightGBM params，平台 `lgb_params` 可以原样透传。

### 2.2 决策

- **P0 DoubleEnsemble：方案 C**。训练走 DatasetH（算法与 Qlib 逐字一致），导出 `DEnsemblePredictor`（子模型 + 子特征 + 子权重 + 特征顺序），推理端零 DatasetH。
- **P1 TRA：先 spike 再决定**。`TRAModel` 是“包装器 + 自己的训练循环 + 序列 DatasetH”，推理需要历史窗口；如果 spike 证明可在现有推理模板内闭环，再按方案 B 接；否则明确不做。
- **P2 图模型**：不排期。前置是标准化“股票关系图”（行业/概念/产业链）数据面，没有图就不接 GATs/HIST/IGMTF。

---

## 3. Phase 0：契约收口与试点（1–2 人日）

### 3.1 模型类型唯一事实源

- [ ] `backend/shared/training/request.py`：删除本地 `ALLOWED_MODEL_TYPES` 字面量，改为
      `from backend.shared.training.capabilities import ALL_MODEL_TYPES as ALLOWED_MODEL_TYPES`。
- [ ] `backend/shared/training/schemas.py`：`ModelType` 与 `ALL_MODEL_TYPES` 对齐。
      建议：保留 Literal（pydantic 需要静态类型），新增契约测试断言
      `set(get_args(ModelType)) == set(ALL_MODEL_TYPES)`；未实现的 `tra`/`hist` 先移除，实施时再加回。
- [ ] `backend/shared/training/capabilities.py`：新增 `QLIB_ENSEMBLE_MODEL_TYPES: frozenset[str]`（P0 放 `densemble`），
      `ALL_MODEL_TYPES = TREE_MODEL_TYPES | DL_MODEL_TYPES | QLIB_ENSEMBLE_MODEL_TYPES`。
- [ ] 新增测试 `backend/tests/test_model_type_single_source.py`：
      `ALL_MODEL_TYPES == REQUEST_MODELS.keys() == MODEL_CAPABILITIES.keys() == MODEL_PARAMS_FIELD.keys() == MODEL_FRAMEWORK.keys()`，
      且 `schemas.ModelType` 的 Literal 集合与之一致。
- [ ] 审计脚本/前端常量：`MODEL_TYPE_FILTER_ORDER` 与后端能力矩阵做一次快照测试（前端 vitest 读 fixture）。

### 3.2 实验状态字段（建议）

- [ ] `ModelCapability` 增加 `status: str = "stable"`（`stable|experimental`），`capability_matrix()` 原样输出。
- [ ] 前端训练页默认只展示 `stable`；`VITE_ENABLE_EXPERIMENTAL_MODELS=1` 时才展示 `experimental`。
      这样 P0 代码可以先合入、验证通过后再改 `status`，避免未验证模型直接出现在生产 UI。
- [ ] 后端提交侧同样拒绝 `experimental`（除非显式 `allow_experimental=true`，仅内部脚本使用）。

### 3.3 试点交付

- [ ] `backend/shared/training/qlib_dataset_adapter.py`（新文件）先落最小实现 + 单测：
      `build_dataset_h(frames, features, segments)` / `build_predict_dataset_h(frame, features)`。
- [ ] 在 `docker/training/` 下用真实数据（建议 `fused189` 或 `l1_factors`，T+5 rank，取 2024–2025 一段）
      跑一次 `DEnsembleModel` 训练 + 导出 + 独立预测对拍；记录：耗时、峰值 RSS、模型体积、预测相关性。
- [ ] TRA spike（时间盒 2 天）：
      `TRAModel(model_config=..., tra_config=...)` 在合成面板 + 真实子集上 fit/predict；
      记录：是否要求 `step_len`/历史窗口、持久化方式（pickle/state_dict）、CPU/GPU 耗时、推理闭环难度。
      产出 `docs/` 附录或代码注释中的 go/no-go 结论。

---

## 4. Phase 1（P0）：DoubleEnsemble 接入

### 4.1 能力与请求契约

| 项 | 取值 |
|---|---|
| `model_type` | `densemble` |
| family | `gbdt_ensemble` |
| params 容器 | 新增 `de_params`（建议）；LightGBM 子模型参数放 `de_params.lgb_params` |
| framework | `lightgbm` |
| regression | ✅ |
| classification | ❌（Qlib 实现只支持 mse 回归） |
| quantile | ❌ |
| rank_loss | ❌ |
| sample_weight | ❌（算法自带 SR，平台样本权重不叠加） |
| group_by_date | ❌ |
| sequence | ❌ |

改动：

- [ ] `capabilities.py`：`MODEL_FAMILIES["densemble"]="gbdt_ensemble"`、`MODEL_PARAMS_FIELD["densemble"]="de_params"`、
      `MODEL_FRAMEWORK["densemble"]="lightgbm"`、`MODEL_CAPABILITIES["densemble"]=ModelCapability(...)`。
- [ ] `schemas.py`：`ModelType` 增加 `densemble`；`ModelCfg` 增加 `de_params: dict = Field(default_factory=dict)`。
- [ ] `per_model.py`：无需改（`REQUEST_MODELS` 自动生成）；`_SHARED_FIELDS` 不加 `de_params`（保持 per-model 严格）。
- [ ] 三个编排器 `_build_config_yaml`（`local_docker/local_process/remote_ssh`）：
      `ModelCfg(..., de_params=payload.get("de_params", {}))`。
- [ ] `request.py`：`de_params` 必须是 object（与 lgb/dl 同口径）；`ALLOWED_MODEL_TYPES` 单源后自动生效。
- [ ] 目标契约：classification/quantile/sample_weight × densemble 在 API 422、训练容器 abort（复用现有 `validate_target_model_combo`）。
- [ ] 能力矩阵测试：`classification`/`quantile`/`sample_weight` 排除集合加入 `densemble`。

### 4.2 DatasetH 适配器（训练用）

新文件：`backend/shared/training/qlib_dataset_adapter.py`

```python
def build_dataset_h(
    train_df, valid_df, test_df, *,
    features: list[str], label_col: str = "label",
    instruments: list[str] | None = None,
) -> DatasetH: ...

def build_predict_dataset_h(
    frame, *, features: list[str], instruments: list[str] | None = None,
) -> DatasetH: ...
```

约定：

- 输入帧统一转成 `(datetime, instrument)` MultiIndex（若输入是 `(instrument, datetime)` 则交换）；
  `symbol` 使用 Qlib 风格（`SH600000`）或先映射到平台前缀式，保证与训练帧一致。
- 列：`MultiIndex([("feature", f) for f in features] + [("label", label_col)])`。
- `DataHandlerLP(instruments=..., start_time=..., end_time=..., data_loader=StaticDataLoader(config=df),
  infer_processors=[], learn_processors=[])` —— **禁用处理器**，因为平台已完成填充/缩尾/Z-score；重复处理会造成训练/推理口径不一致。
- segments：`train/valid/test` 取自三个帧的日期边界；预测 DatasetH 用 `test` = 预测日。
- 内存：帧统一 `float32`（label 可为 float64）；记录 `df.memory_usage` 并在训练日志输出；
  大特征集（>200 列、>500 万行）先做内存估算，超过容器预算时要求开启 `factor_selection` 或降低 `num_models`。
- 单元测试：索引交换、列结构、segments、空帧报错、处理器禁用（值不被改动）。

### 4.3 训练器与导出

新文件：`docker/training/model_trainers/trainers_densemble.py`

- `_train_densemble(cfg, features, train_df, val_df, test_df)`：
  1. 读取 `de_params`：`num_models`（默认 6）、`enable_sr`（默认 True）、`enable_fs`（默认 True）、
     `decay`（默认 0.5；`enable_sr=True` 时必须非空）、`alpha1/alpha2`、`bins_sr/bins_fs`、
     `epochs`（默认 100）、`early_stopping_rounds`、`lgb_params`（透传 LightGBM）。
  2. `build_dataset_h(...)` → `DEnsembleModel(base_model="gbm", loss="mse", **params)` → `fit(dataset)`。
  3. **导出** `DEnsemblePredictor`：
     - `boosters`：`model.ensemble`（`lgb.Booster` 列表）
     - `sub_features`：`model.sub_features`（每子模型的特征列）
     - `sub_weights`：`model.sub_weights`
     - `feature_order`：全局特征顺序
     - `predict(X)`：接受 DataFrame/ndarray；按 `feature_order` 对齐，逐子模型取子特征预测，按 `sub_weights` 加权平均。
  4. **对拍**：导出 predictor 在 test 帧上的预测与 `DEnsembleModel.predict(dataset)` 逐一比较，
     `corr >= 0.999999` 才允许落盘；不通过则训练失败（显式失败）。
  5. 保存：`cloudpickle` → `model.pkl`（自包含类定义，推理端不需要导入训练容器模块）。
- `train.py`：
  - `_ALL_MODEL_TYPES` 已包含 `densemble`；新增分支
    `elif model_type == "densemble": model = _train_densemble(...)`。
  - `_save_model`：`densemble → model.pkl`；`_get_model_framework("densemble") → "lightgbm"`。
  - metadata 增加：`model_class_name="DEnsemblePredictor"`、`is_densemble=True`、`de_params`、
    `sub_features`、`sub_weights`、`feature_order`、`ds_adapter_version=1`。
  - 多模型训练：作为 base model 参与 `types` 列表；OOF/对比指标沿用现有 `_predict_with_model` 分支。
- `_predict_with_model`：`densemble` 分支调用 `model.predict(X_df)`（DataFrame，按名对齐）。

### 4.4 元数据与推理

- [ ] `backend/shared/model_algorithm_meta.py`：
      `ALGO_FRAMEWORKS["densemble"]="lightgbm"`；`ALGO_CLASS_NAMES` 不新增（非 Qlib DL）；
      `_split` 的 `DL_TYPES` 不包含 densemble（避免按 DL 架构重建字段）。
- [ ] `backend/services/engine/inference/model_loader.py` 与 `templates/inference_parquet.py`：
      `.pkl` 分支增加识别：`meta.get("is_densemble")` 或 `model_class_name == "DEnsemblePredictor"` →
      `model.predict(X_df)`（DataFrame），不走 `predict_proba`，不做 `X_values` 破坏列名。
- [ ] `backend/scripts/repair_multi_model_metadata.py`：校正 `model_class_name` 的期望值表加入 densemble
      （拆分多模型时不得继承主模型的 DL 架构字段）。
- [ ] 实时/ONNX：`onnx_exporter.py` 与 `realtime_service.py` 对新类型显式拒绝
      （错误信息“model type densemble is not supported for realtime/ONNX”），并在实时模型可选列表里过滤。
- [ ] 批推/补推：`model_backfill.py`/`batch_predict.py` 走同一模板，确保不误判为 sklearn。

### 4.5 前端

- [ ] `trainingUtils.tsx`：`MODEL_TYPE_OPTIONS` 增加
      `{ value:'densemble', label:'DoubleEnsemble', category:'tree', framework:'lightgbm', tooltip: ... }`。
- [ ] `ParameterConfig.tsx`：新增 de_params 表单（默认值与后端一致）：
      `num_models=6`、`enable_sr=true`、`enable_fs=true`、`decay=0.5`、`epochs=100`、
      `early_stopping_rounds=20`、`lgb_params`（复用 LGB 表单的常用子集）。
      目标配置页依据能力矩阵自动隐藏 classification/quantile/sample_weight 选项。
- [ ] `ModelRegistryPage.tsx`：`MODEL_TYPE_FILTER_ORDER` 增加 `DoubleEnsemble`；展示名映射。
- [ ] `retrainConfig.ts` 自动继承（用 `MODEL_TYPE_OPTIONS`），无需额外改。
- [ ] `npm run typecheck` + 相关 vitest；`npm run dashboard:build` 通过。

### 4.6 测试清单（P0）

| 测试 | 文件（建议） | 断言 |
|---|---|---|
| 能力矩阵 15 行 & 新模型能力 | `backend/tests/test_training_capabilities.py` | densemble 仅 regression；classification/quantile/sample_weight 拒绝 |
| 类型单源 | `backend/tests/test_model_type_single_source.py`（新） | 五处集合一致；schemas Literal 一致 |
| DatasetH 适配器 | `backend/tests/test_qlib_dataset_adapter.py`（新） | 索引/列/segments/float32/处理器禁用/空帧 |
| DEnsemble 训练+导出对拍 | `backend/tests/test_trainers_densemble.py`（新，合成小面板） | fit 成功；导出预测 vs Qlib 预测 corr≥0.999999；decay=None 显式报错 |
| 元数据拆分 | `backend/tests/test_model_algorithm_meta.py` | densemble framework=lightgbm；不重建 DL 架构字段 |
| 推理模板 | `backend/tests/test_inference_template_densemble.py`（新） | `.pkl` 按 DataFrame 预测；列顺序错位可纠正；空列报错 |
| 实时/ONNX 拒绝 | `backend/tests/test_realtime_model_guard.py`（新/扩展现有） | densemble 被显式拒绝 |
| 前端 | `electron/src/pages/training/*.test.tsx`（现有） | 选项/表单/能力联动 |

### 4.7 验收与上线闸门

- **离线横评**（必须）：同一数据集（建议 `fused189`，T+5 rank，CN，2024–2025 walk-forward）对比
  `lightgbm` / `densemble` / `gru`；指标：截面 IC/ICIR、净 TopN（25bp）、换手、MDD、
  HAC t、DSR、PBO（`policy="strict"`）。准入：净 TopN 与 ICIR 不劣于 LGB，且 PBO 不高于 LGB；
  否则不设为默认、不推广。
- **治理**：按 `eval_contract.save_eval_score` 写分，`eval_governance.decide_action` 生成 action；
  禁止绕过评估自动 promote。
- **上线顺序**：代码合入（`status=experimental`，前端默认隐藏）→ 内部脚本训练/横评 →
  人工复核 → `status=stable` 放开。

---

## 5. Phase 2（P1）：TRA（先 spike，后决定）

### 5.1 Spike 闸门（2 天，不通过则关闭）

必须回答：

1. `TRAModel.fit(dataset)` 在真实面板上能否跑通？需要哪些 `model_config` / `tra_config` 键？
2. 序列窗口从哪来：`TRAModel` 内部 DataLoader 是否按 `step_len` 滑窗？推理是否必须提供历史窗口？
3. 持久化：整个 `TRAModel` 能否 `cloudpickle`？还是必须保存 `model`/`tra` state_dict 再重建？
4. 推理闭环：能否在 `inference_parquet.py` 内用最近 N 日数据构造 DatasetH 并 `predict`？内存/耗时多少？
5. 训练成本：CPU/GPU 下 1 个 fold 的耗时、峰值 RSS/显存。

**Go 条件**：1/3/4 全部可行，且单模型推理增量 < 60s、内存增量 < 4GB；否则 No-Go（文档记录，不保留入口）。

### 5.2 若 Go：TRA 接入要点

- 能力：`tra`，family `qlib_dl_ts`，params 复用 `dl_params`；regression ✅，classification/quantile/rank_loss/sample_weight ❌，sequence ✅。
- 训练：`TRAModel(model_config={d_feat, hidden_size, num_layers, dropout, ...},
  tra_config={num_states, hidden_size, rnn_arch, num_layers, dropout, tau, src_info},
  lr, n_epochs, early_stop, ...)`；DatasetH 训练；早停/指标沿用 Qlib。
- 推理：在模板中新增 `tra` 分支：读最近 `step_len` 日 → 构造 DatasetH → `model.predict(dataset)`；
  与现有 `_infer_sequence` 的窗口/预处理逻辑共用，禁止另写一套。
- 元数据：`model_class_name="TRAModel"`、`qlib_dataset_model=True`、`step_len`、`dl_params`、`is_sequence_model=True`。
- 前端：`MODEL_TYPE_OPTIONS` 增加 TRA（category deep_learning），参数表单按上面键位。
- 测试：合成面板 fit/predict、持久化 round-trip、推理模板窗口对齐、能力拒绝、元数据拆分。
- 验收：与 `nativetft`/`gru` 同窗对比；净 TopN/ICIR 不劣于 GRU 才准入。

### 5.3 若 No-Go

- 不新增 `tra` 入口；删除 `schemas.ModelType` 中的死字符；在本文档补一段 spike 结论与重新评估条件。

---

## 6. Phase 3（可选，不排期）

- **图模型（GATs/HIST/IGMTF）**：前置条件是标准化股票关系图（行业/概念/产业链成分 + 时间对齐 + 图 tensor 缓存）。
  没有图数据面就不接；接入时走 DatasetH + 图特征构造，评估增益后再决定。
- **TCTS/ADD/Sandwich/KRNN/SFM/ADARNN**：研究基线，增量收益不确定；只在有明确论文对照需求时接。
- **PipelineTS**：另立“择时/路径预测”产品线，标签、评估、组合层都要单独设计，不复用截面训练契约。

---

## 7. 文件级改动清单

| 文件 | 改动 | Phase |
|---|---|---|
| `backend/shared/training/capabilities.py` | 新集合/模型行/能力/框架/params 字段 | P0/P1 |
| `backend/shared/training/schemas.py` | `ModelType`、`ModelCfg.de_params` | P0 |
| `backend/shared/training/request.py` | `ALLOWED_MODEL_TYPES` 单源；`de_params` 校验 | P0 |
| `backend/shared/training/per_model.py` | 自动生成（无改动） | — |
| `backend/shared/training/qlib_dataset_adapter.py` | 新增 DatasetH 适配器 | P0 |
| `backend/shared/model_algorithm_meta.py` | densemble/tra 框架/类名/序列标记/拆分口径 | P0/P1 |
| `docker/training/model_trainers/trainers_densemble.py` | 新增训练器 + 导出 predictor | P0 |
| `docker/training/model_trainers/trainers_tra.py` | 新增 TRA 训练器（若 Go） | P1 |
| `docker/training/model_trainers/predict.py` | densemble/tra 预测分支 | P0/P1 |
| `docker/training/train.py` | 分支、保存、metadata、框架映射、artifact | P0/P1 |
| `backend/services/engine/training/{local_docker,local_process,remote_ssh}_orchestrator.py` | `de_params` 透传 | P0 |
| `backend/services/engine/inference/model_loader.py` | densemble/tra 加载与预测 | P0/P1 |
| `backend/services/engine/inference/templates/inference_parquet.py` | 同上 | P0/P1 |
| `backend/services/engine/inference/onnx_exporter.py` / `realtime_service.py` | 显式拒绝新类型 | P0 |
| `backend/scripts/repair_multi_model_metadata.py` | 期望类名/框架 | P0/P1 |
| `electron/src/pages/training/trainingUtils.tsx` | 选项 + tooltip | P0/P1 |
| `electron/src/pages/training/ParameterConfig.tsx` | de_params/TRA 表单 | P0/P1 |
| `electron/src/pages/ModelRegistryPage.tsx` | 筛选顺序/展示名 | P0 |
| `backend/tests/*`（见 4.6/5.2） | 新增/扩展 | P0/P1 |

---

## 8. 风险与回滚

| 风险 | 影响 | 缓解 |
|---|---|---|
| DatasetH 与平台预处理重复 | 训练/推理口径漂移 | 处理器全禁；对拍 Qlib 预测；golden 测试 |
| DatasetH 内存放大 | 大表 OOM | float32；特征筛选默认开；内存估算/上限；失败显式报错 |
| 导出 predictor 与 Qlib 预测不一致 | 线上分数错 | 落盘前 corr≥0.999999 强制对拍，失败即训练失败 |
| 多模型拆分继承错架构字段 | 推理 size mismatch | `model_algorithm_meta` 期望表 + `repair_multi_model_metadata` 测试 |
| 前端提前暴露未验证模型 | 用户误用 | `status=experimental` + 前端 flag；验证后转 stable |
| 实时/ONNX 误选 | 实时任务失败 | 显式拒绝 + 可选列表过滤 + 测试 |
| 与现有 13 模型回归 | 旧模型不受影响 | 新分支、新类型；旧路径零改动；全量训练契约测试 |

回滚：删除 `densemble`/`tra` 的 `MODEL_TYPE_OPTIONS` 与能力行、代码路径保留但 `status=experimental` 隐藏；
已训练模型仍可按 metadata 加载（推理分支向后兼容）。

---

## 9. 工作量估算（1 人，按熟悉度浮动）

| 阶段 | 内容 | 人日 |
|---|---|---|
| Phase 0 | 契约收口 + DatasetH 适配器 + 两个 spike | 2–3 |
| P0 | DoubleEnsemble 训练器/导出/推理/前端/测试/横评 | 4–6 |
| P1 | TRA spike（2）+ 若 Go 的训练/推理/前端/测试 | 7–10 |
| 合计 | P0 落地（不含 TRA） | **6–9 人日** |
| 合计 | P0 + TRA | **13–19 人日** |

---

## 10. 任务清单（实施时逐项勾）

### Phase 0
- [ ] `ALLOWED_MODEL_TYPES` 单源化；`schemas.ModelType` 对齐；新增单源契约测试
- [ ] `ModelCapability.status` + 前端 experimental 过滤（可选但建议）
- [ ] `qlib_dataset_adapter.py` + 单测
- [ ] DEnsemble 真实数据 pilot（耗时/内存/对拍）
- [ ] TRA spike + go/no-go 结论

### P0（DoubleEnsemble）
- [ ] 能力行/params/框架/新集合
- [ ] `ModelCfg.de_params` + 三编排器透传 + request 校验
- [ ] `trainers_densemble.py`（fit/导出/对拍）
- [ ] `train.py` 分支/保存/metadata/artifact
- [ ] `_predict_with_model` + 推理模板/模型加载
- [ ] `model_algorithm_meta` + 多模型拆分 + repair 脚本
- [ ] ONNX/实时显式拒绝
- [ ] 前端选项/表单/筛选/typecheck/vitest
- [ ] 单测/契约测试/推理测试
- [ ] 离线横评（净 TopN、HAC、DSR、PBO）+ 评估治理
- [ ] 文档更新（本文档 + `CLAUDE.md` 关键文件如适用）

### P1（TRA，Go 后）
- [ ] 能力行/params（dl_params）/sequence 标记
- [ ] `trainers_tra.py` + 持久化
- [ ] 推理 template 序列 DatasetH 分支
- [ ] 元数据拆分/前端/测试
- [ ] 横评准入

---

## 11. 未决问题（实施前拍板）

1. `de_params` 独立容器 vs 复用 `dl_params`：本方案推荐独立 `de_params`，语义清晰、前端表单好做；若想少改 schema，可复用 `dl_params` 但键名需加 `de_` 前缀。
2. 是否允许 `densemble` 参与多模型 `ensemble/stacking`：建议允许作为 base model，但 OOF 预测成本约等于 `num_models × LGB`，需在 UI 标注预计耗时。
3. `num_models`/`epochs` 的默认值与上限：建议 6/100，上限 10/300；超过需显式确认。
4. DatasetH 内存上限与特征数上限：建议 >200 特征或 >600 万行时强制开启 `factor_selection` 或显式确认。
5. TRA 若 No-Go，是否保留 `schemas.ModelType` 的 `tra`：不保留，避免第二条漂移。
