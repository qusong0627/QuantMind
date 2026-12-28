# QuantMind 默认策略手册

> 版本：2026-12
> 适用范围：AI-IDE 策略模板 / 回测中心默认策略
> 说明：本文档以 `strategy_templates/` 目录下的 12 对 `*.json + *.py` 模板为唯一真源，整理 QuantMind 内置的 12 个默认策略，覆盖策略逻辑、参数含义、适用场景与风险提示。

---

## 一、策略总览

| # | 策略 ID | 策略名称 | 类名 | 信号源 | Top-K | 核心特征 |
|---|---------|---------|------|--------|-------|---------|
| 1 | `standard_topk` | 默认 Top-K 选股策略 | `RedisTopkStrategy` | 模型预测 | 50 | Top-K + `n_drop` 低换手轮动 |
| 2 | `long_short_topk` | 多空 TopK 策略 | `RedisLongShortTopkStrategy` | 模型预测 | 50/50 | 多空双向敞口 + 5 日调仓 |
| 3 | `score_weighted` | 得分加权组合策略 | `RedisWeightStrategy` | 模型预测 | 50 | 按分数比例加权 + 单票上限 |
| 4 | `momentum` | 趋势动量策略 | `RedisMomentumStrategy` | 模型预测 | 30 | 20 日动量因子融合（权重 0.3） |
| 5 | `dynamic_position_topk` | 动态仓位 TOPK 策略 | `DynamicPositionTopkStrategy` | 模型预测 | 50 | 全市场均分择时（100% / 50% 仓位） |
| 6 | `dynamic_universe_topk` | 动态股票池 TOPK 策略 | `DynamicUniverseTopkStrategy` | 模型预测 + 沪深300 | 50 | 均分择时 + 负分切换沪深300防御池 |
| 7 | `dynamic_risk_topk` | 动态风控 TOPK 策略 | `DynamicRiskTopkStrategy` | 模型预测 + 沪深300 | 50 | 均分择时 + 换池 + 指数急跌降仓 |
| 8 | `value_growth` | 价值成长策略 | `RedisRecordingStrategy` | 模型预测 | 30 | 市值 + PE/PB/PS + TTM 营收净利润过滤 |
| 9 | `adaptive_drift` | 自适应动态调仓策略 | `RedisRecordingStrategy` | 模型预测 | 50 | 宽 Top-K + 较高换手应对风格漂移 |
| 10 | `deep_time_series` | 深度学习时序策略 | `RedisRecordingStrategy` | 时序模型预测 | 30 | 面向 GRU/LSTM 等深度时序模型信号 |
| 11 | `StopLoss` | 止损止盈策略 | `RedisStopLossStrategy` | 模型预测 | 30 | 止损 -10% / 止盈 +20% 强制平仓 |
| 12 | `alpha_cross_section` | 截面 Alpha 预测策略 | `RedisWeightStrategy` | 模型预测 | 50 | 截面按预测分加权 + 单票上限 5% |

---

## 二、策略详解

### 1. 默认 Top-K 选股策略（`standard_topk`）

**文件**：`strategy_templates/standard_topk.py` / `strategy_templates/standard_topk.json`  
**策略类**：`RedisTopkStrategy`（继承 `DynamicRiskMixin`、`TopkDropoutStrategy`、`RedisLoggerMixin`）

**逻辑**：
- 按模型预测分数（`<PRED>`）对候选市场排序，等权持有**前 50 只**标的，默认开启 `only_tradable=True` 过滤停牌与涨跌停标的
- 采用 TopkDropout 低换手轮动机制：将当前持仓按当日预测分数排序，每期最多淘汰末位 **10 只**（`n_drop`），并从非持仓候补高分股中补足至 `topk` 只
- 模板实盘/回测建议参数默认每 **3 个交易日**调仓一次（`rebalance_days=3`），执行风控默认 `max_buy_drop=-0.03`、`stop_loss=-0.08`

**参数**：

| 参数 | 默认值 | 范围 / 来源 | 说明 |
|------|--------|------------|------|
| `signal` | `<PRED>` | `py` | 模型预测分数信号 |
| `topk` | 50 | `5 ~ 100` | 持仓股票总数 |
| `n_drop` | 10 | `0 ~ 200` | 每期最大替换数（`0` 为全量调仓） |
| `rebalance_days` | 3 | `1 ~ 60`（`json` 模板与实盘默认） | 调仓周期（交易日），策略类未显式传参时默认 1 |

**适用场景**：作为基准选股策略，适合大多数量化组合的基线配置。换手温和、容量适中。

**风险提示**：Top-K 集中于高分股票，若模型信号失效可能集中于少数板块，建议配合行业分散。

---

### 2. 多空 TopK 策略（`long_short_topk`）

**文件**：`strategy_templates/long_short_topk.py` / `strategy_templates/long_short_topk.json`  
**策略类**：`RedisLongShortTopkStrategy`（继承 `DynamicRiskMixin`、`WeightStrategyBase`、`RedisLoggerMixin`）

**逻辑**：
- 做多：取预测分数最高的 **50 只**（`topk`，且分数高于 `min_score`）
- 做空：取预测分数最低的 **50 只**（`short_topk`）
- 多头与空头分别按分数绝对值归一化，并映射到目标多空敞口：默认做多 **100%** 仓位（`long_exposure=1.0`）、做空 **100%** 仓位（`short_exposure=1.0`），单票绝对权重上限 **5%**（`max_weight=0.05`）
- 每 **5 个交易日**调仓一次（`rebalance_days=5`），降低双边交易频率（注：是否允许融券做空由回测/交易账户层配置控制，模板 `kwargs` 中不含 `enable_short_selling`）

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `10 ~ 200` | 多头持仓股票数 |
| `short_topk` | 50 | `0 ~ 200` | 空头持仓股票数 |
| `min_score` | 0.0 | - | 做多最低分数门槛 |
| `max_weight` | 0.05 | `0.01 ~ 0.2` | 单票绝对权重上限（5%） |
| `long_exposure` | 1.0 | `0.0 ~ 2.0` | 多头总敞口 |
| `short_exposure` | 1.0 | `0.0 ~ 2.0` | 空头总敞口 |
| `rebalance_days` | 5 | `1 ~ 60` | 调仓周期（交易日） |

**适用场景**：市场中性策略，适合对模型选股能力有较强信心、希望剥离大盘 Beta 风险的投资组合。

**风险提示**：做空需融券渠道；多空双向放大交易成本；空头端模型预测易受小盘股流动性影响。

---

### 3. 得分加权组合策略（`score_weighted`）

**文件**：`strategy_templates/score_weighted.py` / `strategy_templates/score_weighted.json`  
**策略类**：`RedisWeightStrategy`（继承 `PriceFrameMixin`、`DynamicRiskMixin`、`SimpleWeightStrategy`、`RedisLoggerMixin`）

**逻辑**：
- 在归一化前先剔除停牌和涨停标的，筛选分数大于 `min_score`（0.0）的**前 50 名**
- 按预测分数**比例分配权重**（`权重 = Score / Sum(Scores)`），分数越高权重越大
- 单票权重上限 **5%**（`max_weight=0.05`），超出部分按剩余标的迭代重分配

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `10 ~ 200` | 参与权重分配的股票数 |
| `min_score` | 0.0 | - | 最低参与分数 |
| `max_weight` | 0.05 | `0.01 ~ 0.2` | 单票持仓上限 |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

**适用场景**：风险偏好中性，希望权重随信号强度调整的增强型组合。

---

### 4. 趋势动量策略（`momentum`）

**文件**：`strategy_templates/momentum.py` / `strategy_templates/momentum.json`  
**策略类**：`RedisMomentumStrategy`（位于 `backend.services.engine.qlib_app.utils.extended_strategies`，继承 `RedisTopkStrategy`）

**逻辑**：
- 在 Top-K 选股基础上叠加**动量因子**：结合过去 **20 日**（`momentum_period`）收益率动量
- 融合公式：`rank_score = zscore_clip(model_score, ±3) + momentum_weight * zscore_clip(momentum_factor, ±3)`（默认 `momentum_weight=0.3`，对齐量纲后作为相对模型分的增强系数）
- Top-K 30 只，每期最多替换 6 只

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 30 | `5 ~ 100` | 选股数量 |
| `n_drop` | 6 | `1 ~ 50` | 每期替换数量 |
| `momentum_period` | 20 | `5 ~ 60` | 动量回看周期（天） |
| `momentum_weight` | 0.3 | `0.0 ~ 1.0` | 动量因子强度 |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

**适用场景**：趋势市占优，适合对短期动量有一定偏好的进攻型配置。

---

### 5. 动态仓位 TOPK 策略（`dynamic_position_topk`）

**文件**：`strategy_templates/dynamic_position_topk.py` / `strategy_templates/dynamic_position_topk.json`  
**策略类**：`DynamicPositionTopkStrategy`（继承 `RedisWeightStrategy`）

**逻辑**：
- **选股**：复刻 TopkDropout 低换手轮动逻辑（`topk=50`、`n_drop=10`），剔除停牌和涨停标的，选中标的等权分配目标权重，默认每 **3 个交易日**调仓一次
- **均分动态仓位**：在调仓日取上一交易日全市场全部有预测股票的预测均值（无前视偏差，与「大盘分析 → 全市场均分时序」一致）：
  - 均分 ≥ `score_threshold`（0.0）→ 目标仓位 **100%**（`pos_up=1.0`）
  - 均分 < `score_threshold`（0.0）→ 目标仓位 **50%**（`pos_down=0.5`）
- **严格目标仓位执行**：通过 `get_risk_degree()` 返回目标仓位系数，当前持仓高于目标会主动卖出降仓、低于目标会补仓

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `5 ~ 200` | 持仓股票数量 |
| `n_drop` | 10 | `0 ~ 200` | 每期最大替换数量（`0` = 不主动换仓） |
| `rebalance_days` | 3 | `1 ~ 60` | 调仓周期（交易日） |
| `dynamic_exposure` | `True` | - | 启用动态仓位暴露 |
| `score_threshold` | 0.0 | - | 全市场预测均分多空分界 |
| `pos_up` / `pos_down` | 1.0 / 0.5 | - | 均分正 / 负时的目标仓位 |

> 执行风控默认：`max_buy_drop=-0.03`、`stop_loss=-0.08`。

**适用场景**：希望保留全市场 Top-K 选股能力，并在全市场预期转弱时自动降仓防守的稳健型组合。

---

### 6. 动态股票池 TOPK 策略（`dynamic_universe_topk`）

**文件**：`strategy_templates/dynamic_universe_topk.py` / `strategy_templates/dynamic_universe_topk.json`  
**策略类**：`DynamicUniverseTopkStrategy`（继承 `RedisWeightStrategy`）

**逻辑**：
- 在「动态仓位 TOPK」基础上加入**动态股票池切换**：
  - 调仓日全市场预测均分 ≥ `score_threshold`（0.0）→ 使用**全市场股票池**，目标仓位 **100%**（`pos_up=1.0`）
  - 调仓日全市场预测均分 < `score_threshold`（0.0）→ 切换至 **沪深300 防御股票池**（`defensive_universe="csi300"`，按交易日取当日成分股），目标仓位 **50%**（`pos_down=0.5`）
- 均分计算始终基于全市场预测，不受换池影响；选股保留 Top-K + `n_drop` 低换手轮动与停牌/涨停过滤，仓位严格按目标执行

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `5 ~ 200` | 持仓股票数量 |
| `n_drop` | 10 | `0 ~ 200` | 每期最大替换数量 |
| `rebalance_days` | 3 | `1 ~ 60` | 调仓周期（交易日） |
| `dynamic_exposure` | `True` | - | 启用动态仓位暴露 |
| `score_threshold` | 0.0 | - | 全市场预测均分多空分界 |
| `pos_up` / `pos_down` | 1.0 / 0.5 | - | 均分正 / 负时的目标仓位 |
| `defensive_universe` | `"csi300"` | - | 均分转负时切换的防御股票池 |

> 执行风控默认：`max_buy_drop=-0.03`、`stop_loss=-0.08`。

**适用场景**：希望在市场情绪走弱时同时降仓并收缩至大盘蓝筹防御池，降低中小盘回撤风险的组合。

---

### 7. 动态风控 TOPK 策略（`dynamic_risk_topk`）

**文件**：`strategy_templates/dynamic_risk_topk.py` / `strategy_templates/dynamic_risk_topk.json`  
**策略类**：`DynamicRiskTopkStrategy`（继承 `RedisWeightStrategy`）

**逻辑**：在「动态股票池 TOPK」基础上叠加快速崩盘过滤，形成三层风控：
- **均分择时 + 换池**：上一交易日全市场预测均分 ≥ 0 → 全市场池 + 100% 仓位；< 0 → 沪深300池 + 50% 仓位
- **快速崩盘过滤**：沪深300（`SH000300`）近 10 日跌幅 ≤ -6% 或近 5 日跌幅 ≤ -4% 时，次日切换至防御池并将目标仓位降至 **30%**（`crash_exposure=0.3`），维持 **3 个交易日**（`crash_hold_days=3`）
- **每日仓位检查**：风险档位或防御池状态变化当天会强制触发一次调仓以对齐目标仓位；常规选股仍按 **3 个交易日**低换手轮动

**参数**：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `signal` | `<PRED>` | 模型预测分数 |
| `topk` | 50 | 持仓数量 |
| `n_drop` | 10 | 每期最多替换数量 |
| `rebalance_days` | 3 | 选股调仓周期（交易日） |
| `dynamic_exposure` | `True` | 启用动态仓位暴露 |
| `score_threshold` | 0.0 | 均分多空分界 |
| `pos_up` / `pos_down` | 1.0 / 0.5 | 正分 / 负分目标仓位 |
| `defensive_universe` | `"csi300"` | 负分 / 急跌时的防御池 |
| `crash_filter` | `True` | 启用指数快速崩盘过滤 |
| `crash_exposure` | 0.3 | 急跌触发后的目标仓位 |
| `crash_ret10` / `crash_ret5` | -0.06 / -0.04 | 10 日 / 5 日沪深300跌幅阈值 |
| `crash_hold_days` | 3 | 急跌状态维持交易日数 |

> 执行风控默认：`max_buy_drop=-0.03`、`stop_loss=-0.08`。

**适用场景**：希望保留 Top-K 选股 Alpha，同时对单边急跌行情具备更强回撤控制的稳健型组合。

---

### 8. 价值成长策略（`value_growth`）

**文件**：`strategy_templates/value_growth.py` / `strategy_templates/value_growth.json`  
**策略类**：`RedisRecordingStrategy`  
**适用市场**：A 股（`markets: ["a_share"]`）

**逻辑**：
- 在 Top-K 选股（`topk=30`、`n_drop=5`）基础上，通过 `FundamentalFilterMixin` 读取 QuantDB `features_daily` 上一交易日快照，叠加**规模 + 估值 + 经营质量**硬过滤：
  - 总市值 10 亿 ~ 500 亿（`f_total_mv_min=1e9`、`f_total_mv_max=5e10`）
  - 流通市值 ≥ 5 亿（`f_float_mv_min=5e8`）
  - PE（TTM）在 `0 ~ 25` 之间（`f_pe_ttm_min=0.0`、`f_pe_ttm_max=25`，负值或缺失标的不会进入候选池）
  - PB ≤ 3.5（`f_pb_max=3.5`）、PS（TTM）≤ 6.0（`f_ps_ttm_max=6.0`）
  - TTM 净利润 ≥ 5000 万（`f_net_profit_ttm_min=5e7`）、TTM 营收 ≥ 5 亿（`f_revenue_ttm_min=5e8`）

**参数**：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `signal` | `<PRED>` | 模型预测分数 |
| `topk` | 30 | 目标持仓股票数 |
| `n_drop` | 5 | 每次调仓最大替换数 |
| `f_total_mv_min` / `f_total_mv_max` | `1e9` / `5e10` | 总市值区间（10 亿 ~ 500 亿元） |
| `f_float_mv_min` | `5e8` | 流通市值下限（5 亿元） |
| `f_pe_ttm_min` / `f_pe_ttm_max` | `0.0` / `25` | PE（TTM）区间 |
| `f_pb_max` | `3.5` | PB 上限 |
| `f_ps_ttm_max` | `6.0` | PS（TTM）上限 |
| `f_net_profit_ttm_min` | `5e7` | TTM 净利润下限（5000 万元） |
| `f_revenue_ttm_min` | `5e8` | TTM 营收下限（5 亿元） |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。注：TTM 营收和净利润属于经营质量规模门槛，不等同于同比增长率。

**适用场景**：偏好估值合理、具备一定规模与盈利能力的 A 股价值成长风格。

---

### 9. 自适应动态调仓策略（`adaptive_drift`）

**文件**：`strategy_templates/adaptive_drift.py` / `strategy_templates/adaptive_drift.json`  
**策略类**：`RedisRecordingStrategy`

**逻辑**：
- 采用模型信号驱动的 Top-K 选股，配置较宽选股宽度（`topk=50`）与较高轮换数（`n_drop=10`），以灵活换手应对市场风格与概念漂移
- 模板 `kwargs` 不额外硬编码动态仓位开关（如需按市场状态调仓，可在回测/托管配置中开启平台动态仓位）

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `10 ~ 100` | 基准选股数量 |
| `n_drop` | 10 | - | 每期最大替换数量 |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

**适用场景**：风格轮动较快的市场环境，希望通过较宽持仓与灵活轮换提升适应性的组合。

---

### 10. 深度学习时序策略（`deep_time_series`）

**文件**：`strategy_templates/deep_time_series.py` / `strategy_templates/deep_time_series.json`  
**策略类**：`RedisRecordingStrategy`

**逻辑**：
- 面向 GRU / LSTM 等深度时序模型产出的预测信号（`pred.pkl`）驱动的 TopK-Dropout 选股
- 按预测分取前 **30 只**，每期最多替换 **6 只**

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 深度学习时序模型预测分数（需先训练或指定对应模型） |
| `topk` | 30 | `5 ~ 100` | 选股数量 |
| `n_drop` | 6 | `1 ~ 10` | 最大调仓数 |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

**适用场景**：使用深度学习时序模型作为信号源的选股策略。

---

### 11. 止损止盈策略（`StopLoss`）

**文件**：`strategy_templates/StopLoss.py` / `strategy_templates/StopLoss.json`  
**策略类**：`RedisStopLossStrategy`（继承 `DynamicRiskMixin`、`TopkDropoutStrategy`、`RedisLoggerMixin`）

**逻辑**：
- 在标准 Top-K 选股（`topk=30`、`n_drop=6`）基础上叠加个股硬性止损/止盈规则
- **止损线 -10%**（`stop_loss=-0.10`）：持仓浮亏达到 10% 时强制平仓并从选股池剔除
- **止盈线 +20%**（`take_profit=0.20`）：持仓浮盈达到 20% 时锁定利润

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 30 | `5 ~ 100` | 选股数量 |
| `n_drop` | 6 | - | 每期最大替换数 |
| `stop_loss` | -0.10 | `-0.3 ~ -0.01` | 止损阈值（-10%） |
| `take_profit` | 0.20 | `0.05 ~ 0.5` | 止盈阈值（+20%） |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

**适用场景**：对单票回撤敏感、需要明确止损/止盈纪律的投资者。

---

### 12. 截面 Alpha 预测策略（`alpha_cross_section`）

**文件**：`strategy_templates/alpha_cross_section.py` / `strategy_templates/alpha_cross_section.json`  
**策略类**：`RedisWeightStrategy`

**逻辑**：
- 剔除停牌和涨停标的后，对预测分数大于 `min_score`（0.0）的前 **50 只**标的按预测分比例分配权重，单票权重上限 **5%**（`max_weight=0.05`）
- 与「得分加权组合策略（`score_weighted`）」共享同一核心配置口径，适合作为截面机器学习模型的默认加权起点

**参数**：

| 参数 | 默认值 | 范围 | 说明 |
|------|--------|------|------|
| `signal` | `<PRED>` | - | 模型预测分数 |
| `topk` | 50 | `10 ~ 200` | 参与权重的标的数量 |
| `min_score` | 0.0 | - | 最低参与分数 |
| `max_weight` | 0.05 | `0.01 ~ 0.2` | 单票持仓上限（5%） |

> 实盘默认调仓周期：`rebalance_days=3`（`live_defaults`）。

---

## 三、策略参数速查表

| 策略 ID | 策略名称 | `topk` | `n_drop` | 默认调仓周期（模板/实盘） | 单票上限 | 核心风控 / 过滤要点 |
|---------|---------|--------|----------|--------------------------|---------|-------------------|
| `standard_topk` | 默认 Top-K 选股 | 50 | 10 | 3 日 | - | 低换手轮动 + 停牌/涨跌停过滤 |
| `long_short_topk` | 多空 TopK | 50/50 | - | 5 日 | 5% | 多空 100%/100% 双向敞口 |
| `score_weighted` | 得分加权组合 | 50 | - | 3 日（实盘） | 5% | `min_score > 0` + 权重上限 |
| `momentum` | 趋势动量 | 30 | 6 | 3 日（实盘） | - | 20 日动量（权重 0.3） |
| `dynamic_position_topk` | 动态仓位 TOPK | 50 | 10 | 3 日 | - | 均分 ≥ 0 满仓 / < 0 五成仓 |
| `dynamic_universe_topk` | 动态股票池 TOPK | 50 | 10 | 3 日 | - | 均分 < 0 切沪深300 + 五成仓 |
| `dynamic_risk_topk` | 动态风控 TOPK | 50 | 10 | 3 日（变档即调） | - | 均分换池 + 指数急跌降三成仓 |
| `value_growth` | 价值成长 | 30 | 5 | 3 日（实盘） | - | 市值 + PE/PB/PS + TTM 营收净利 |
| `adaptive_drift` | 自适应动态调仓 | 50 | 10 | 3 日（实盘） | - | 宽持仓 + 灵活换手 |
| `deep_time_series` | 深度学习时序 | 30 | 6 | 3 日（实盘） | - | 需配套 GRU/LSTM 时序预测信号 |
| `StopLoss` | 止损止盈 | 30 | 6 | 3 日（实盘） | - | 单票 -10% 止损 / +20% 止盈 |
| `alpha_cross_section` | 截面 Alpha 预测 | 50 | - | 3 日（实盘） | 5% | 截面分数加权 + 权重上限 |

---

## 四、使用说明

### 4.1 在 AI-IDE 中使用
1. 进入 AI-IDE 页面，编辑器左侧选择「策略模板」
2. 选择任一模板（如「默认 Top-K 选股策略」）
3. 编辑器加载模板代码，`<PRED>` 会被自动替换为当前所选模型的预测信号
4. 可直接运行回测或调整 `STRATEGY_CONFIG` 参数

### 4.2 参数调整建议
- **`topk`**：持仓数量，越大越分散、越小越集中。50 适合中等规模，30 更集中
- **`n_drop`**：换手控制，越大换手越高、信号响应越快。6-10 较常见
- **`rebalance_days`**：调仓频率，1=日频（高换手）、3-5=中低频（控成本）
- **`max_weight`**：单票集中度，5% 较分散，10% 以上更集中
- **风控档位**（动态仓位 / 动态股票池 / 动态风控）：默认均分正 100%、负 50%（动态风控叠加指数急跌 30%），可根据风险预算微调

### 4.3 信号源说明
- 所有策略的 `signal` 默认为 `<PRED>`，即所选模型的每日预测分数
- 模型信号来自 QuantMind 推理引擎（`engine_signal_scores`），每个交易日更新
- 可选模型包括：LGB/XGB/CatBoost 树模型、深度学习时序模型、融合模型

---

## 五、风险提示（免责声明）

1. **策略仅供研究学习**，不构成投资建议
2. 历史回测不代表未来收益，模型信号存在失效风险
3. 做空策略（多空 TopK）需确认券商融券可用性及融券成本
4. 较高换手配置（如 `rebalance_days=1` 或较大 `n_drop`）需充分评估交易成本与冲击成本
5. 止损止盈在极端行情（跳空 / 一字跌停）下可能无法按预设价位成交
6. 价值成长等基本面过滤策略依赖 QuantDB `features_daily` 数据及时同步
7. 使用前请充分理解策略逻辑，并根据自身风险承受能力调整参数

---

*本文档基于 `strategy_templates/` 实际源码整理，覆盖 AI-IDE 内置全部 12 个默认策略。*
