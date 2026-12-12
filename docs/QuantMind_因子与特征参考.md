# QuantMind 因子与特征参考

> **说明（2026）**：模型训练与推理特征统一由 QuantDB `6_ml_datasets/alpha_library`（Alpha101+GTJA191+Alpha158，429 列）与 `l1_l2_factors` 提供，标准训练特征目录定义在 `config/features/model_training_feature_catalog_v1.json`（共 **534 维**，15 个业务分类）。原 `Alpha158Ext` 处理器及 `EXT_*` 命名已移除。

## 1. 标准特征目录与基础价量因子（534 维）

训练中心与推理链路不再依赖 `Alpha158Ext`，而是直接读取 QuantDB `6_ml_datasets/alpha_library` 与 `l1_l2_factors`，并按 `config/features/model_training_feature_catalog_v1.json` 组织为 534 维标准特征，涵盖：

| 类别 | 示例特征 | 说明 |
|------|----------|------|
| **基础行情 (OHLCV)** | `open`, `high`, `low`, `close`, `volume` | 后复权日行情基础字段 |
| **动量 (`mom_`)** | `mom_ret_1d`, `mom_ret_5d`, `mom_ret_20d`, `mom_ret_60d` | 多窗口收益率与动量特征 |
| **波动率 (`vol_`)** | `vol_std_5`, `vol_std_20`, `vol_atr_14`, `vol_parkinson` | 历史波动率、ATR 与极差/跳跃风险 |
| **流动性 (`liq_`/`turn_`/`amt_`)** | `liq_turnover_os`, `liq_volume_ma_10`, `turn_20`, `amt_log` | 成交量、成交额与换手率衍生指标 |
| **技术指标 (`tech_`/经典指标)** | `tech_bb_width`, `tech_cci_20`, `tech_adx_14`, `macd_dif`, `rsi_14` | 布林带、CCI、ADX、MACD、KDJ、RSI 等 |
| **GTJA Alpha191 (`gtja_`)** | `gtja_016`, `gtja_032`, `gtja_062`, `gtja_083` | 国泰君安 Alpha191 经典价量因子 |

完整 534 维特征清单、覆盖率与实测 IC/ICIR 可直接查阅 `config/features/model_training_feature_catalog_v1.json` 或通过 `GET /api/v1/models/feature-catalog` 获取。

## 2. 现行扩展特征体系（资金流 / 微观结构 / 波动 / 基本面等）

替代已移除的 `EXT_*` 扩展微结构因子，现行 QuantDB 因子体系按前缀划分为以下核心扩展类别：

| 类别 | 前缀 | 代表特征 | 说明 |
|------|------|----------|------|
| **资金流** | `flow_` | `flow_net_amount`, `flow_net_amount_ratio`, `flow_large_net_amount`, `flow_large_net_ratio` | 主力/大单/中单净流入及金额占比 |
| **微观结构** | `micro_` | `micro_qsp_equal`, `micro_esp_equal`, `micro_vpin_8`, `micro_vpin_20`, `micro_vpin_50` | 高频买卖价差、盘口流动性与 VPIN 知情交易概率 |
| **已实现波动与跳跃** | `vol_` | `vol_std_20`, `vol_atr_14`, `vol_parkinson`, `vol_jump_*` | 滚动波动率、极差波动与跳空冲击分解 |
| **基本面与估值** | `fun_` / 财务列 | `fun_mv`, `fun_total_mv`, `fun_turnover_20`, `pe_ttm`, `pe_static`, `ps_ttm` | 市值、换手与估值/盈利基础特征 |
| **风格因子** | `style_` | `style_ln_mv_total`, `style_ln_mv_float`, `style_bp`, `style_ep_ttm`, `style_smb` | 市值、价值、盈利等横截面风格暴露 |
| **行业与概念** | `ind_` / `concept_` | `ind_ret_5d`, `ind_vol_20`, `ind_code_l1`, `concept_hot_score`, `concept_momentum_top3` | 申万行业动量/编码与题材概念热度 |
| **筹码与持仓结构** | `chip_` / `ca_` | `chip_profit_ratio_20`, `chip_concentration_20`, `ca_n_pis`, `ca_hhi_disc` | 筹码获利盘/集中度与披露持仓结构 |
| **自建因子** | `custom_` | `custom_ret_1d`, `custom_amp_1d`, `custom_close_pos`, `custom_vol_ratio_5` | 平台内置价量自建因子 |

## 3. 基本面硬过滤因子（按列动态读取）

通过 `FundamentalFilterMixin`（底层经 `FundamentalAligner` 对接 `QuantDBDataHub` 动态按列读取，不再限制为固定 88 维），策略 `kwargs` 中传入 `f_{field}_{op}` 即可启用硬过滤：

| 类别 | 常用字段 | 说明 |
|------|----------|------|
| **市值** | `total_mv`, `float_mv` | 总市值、流通市值 |
| **盈利** | `roe`, `roa`, `gross_margin`, `net_profit` | ROE、ROA、毛利率、净利润 |
| **估值** | `pe_ttm`, `pb`, `ps` | 滚动市盈率（PE_TTM）、市净率、市销率 |
| **成长** | `revenue_yoy`, `net_profit_yoy` | 营收同比、净利同比 |
| **质量** | `is_st`, `audit_opinion` | ST 标识、审计意见 |

操作符后缀：`_max` (`<=`)、`_min` (`>=`)、`_not` (`!=`)、`_in`（包含）。  
示例：`f_total_mv_min: 1e9`, `f_pe_ttm_max: 50`, `f_is_st_not: 1`, `f_roe_min: 0.1`。

## 4. RD-Agent 因子演化

由 `backend/services/engine/quantbot/rd_agent_launcher.py`（`RDAgentLauncher`）统一编排启动：
- **执行方式**：优先通过 Docker SDK 启动 `quantmind-rdagent` 单次容器运行 `/app/scripts/rd_agent/rd_agent_run.py`（开发环境无 Docker 时自动回落本地 subprocess 执行该脚本）
- **输入**：按 `factor_type` 自动生成的种子因子（`SEED_FACTOR_TEMPLATES`）+ 任务参数（`--task-id`、`--user-id`、`--seed`、`--loop-n`、`--provider-uri`）
- **输出**：演化产出的因子按 `task_id` 存入 `rd_agent_factors` 表，并在任务完成后汇总 IC、Sharpe 等评估指标

## 5. 因子推荐场景

| 场景 | 推荐因子 |
|------|----------|
| **低波动策略** | `vol_std_20`, `vol_atr_14`, `vol_parkinson` + `mom_ret_20d` |
| **价值因子** | `style_bp`, `style_ep_ttm`, `pe_ttm` + `f_roe_min` 硬过滤 |
| **动量因子** | `mom_ret_5d`, `mom_ret_20d`, `gtja_016` |
| **资金流与微结构** | `flow_net_amount_ratio`, `flow_large_net_ratio`, `micro_vpin_20` |
| **质量因子** | `f_roe_min` + `f_revenue_yoy_min` + `f_is_st_not` 组合过滤 |
| **流动性因子** | `liq_turnover_os`, `turn_20`, `amt_log` 组合 |
