# QuantMind 策略编写手册 v2.0 (基本面过滤与对齐版)

## 1. 核心理念：统一对齐 (Single Source of Truth)

为了彻底解决“回测完美，实盘踩坑”的指标不一致问题，QuantMind 引入了**基本面统一对齐器 (`FundamentalAligner`)**（`backend/shared/fundamental_aligner.py`）。
- **统一数据源**：训练、回测与实盘筛选统一通过 `QuantDBDataHub` 读取 QuantDB `features_daily` 宽表，不再依赖独立的离线 parquet 同步文件。
- **防前视偏差**：回测中 `RedisRecordingStrategy` 通过 `_fundamental_filtered_signal` 强制使用**上一交易日（T-1）**的 `features_daily` 快照执行 `f_*` 过滤，确保 T 日开盘决策只使用 T-1 日收盘前已可得的数据。

---

## 2. 简洁模式：参数化过滤 (Mixin 2.0)

你不再需要编写复杂的过滤代码，只需在 `STRATEGY_CONFIG` 的 `kwargs` 中通过 `f_` 前缀直接配置过滤条件（`FundamentalFilterMixin` 会自动识别并交由 `fundamental_aligner.filter_instruments` 执行）。

### 2.1 参数语法规则

| 语法示例 | 逻辑意义 | 内部操作符 |
| :--- | :--- | :--- |
| `f_{field}_max` | 指标**小于等于**该值 | `<= (le)` |
| `f_{field}_min` | 指标**大于等于**该值 | `>= (ge)` |
| `f_{field}_not` | 指标**不等于**该值 | `!= (ne)` |
| `f_{field}_in` | 指标**属于**该集合 | `in (isin)` |
| `f_{field}` (无后缀) | 指标**等于**该值 | `== (eq)` |

### 2.2 常用字段分组（`features_daily` 真实字段）

`f_*` 参数只能引用 QuantDB `features_daily` 中真实存在的列名（缺失列会被对齐器记录 Warning 并静默跳过）：

- **规模与估值**：`total_mv`（总市值，元）、`float_mv`（流通市值，元）、`pe_ttm`、`pe_static`、`pb`、`ps_ttm`、`dividend_rate`
- **经营质量（TTM / 财报）**：`revenue_ttm`（营业收入 TTM，元）、`net_profit_ttm`（净利润 TTM，元）、`annual_net_profit`（年化净利润，元）、`equity`（净资产，元）
- **行情与技术指标**：`pct_change`、`ma_gap_5`、`ma_gap_20`、`rsi_14`、`kdj_j`、`macd_hist`、`vol_std_20`、`vol_std_60`、`vol_atr_14`、`beta_20`、`vol_to_ma5`
- **行业与成分/标记（2026-09 起新增列）**：`industry_name`（行业名称）、`industry_code`、`in_hs300`（0/1，沪深300成分）、`is_hsgt`（0/1，陆股通）、`is_margin`（0/1，两融标的）、`total_cap_yi`（总市值，亿元）、`float_mv_yi`（流通市值，亿元）

---

## 3. `features_daily` 常用因子速查表

下表列出策略过滤中最常用的 `features_daily` 真实字段及单位口径（以本地 QuantDB 最新分区 schema 与 `backend/services/engine/data_platform/quantdb_hub.py` 为准）：

| 分类 | 字段代码 | 含义 | 单位 / 格式 |
| :--- | :--- | :--- | :--- |
| **规模估值** | `total_mv` | 总市值 | 元 (CNY) |
| | `float_mv` | 流通市值 | 元 (CNY) |
| | `total_cap_yi` | 总市值（亿元口径） | 亿元 |
| | `float_mv_yi` | 流通市值（亿元口径） | 亿元 |
| | `pe_ttm` | 动态市盈率 (TTM) | 倍 |
| | `pe_static` | 静态市盈率 | 倍 |
| | `pb` | 市净率 | 倍 |
| | `ps_ttm` | 市销率 (TTM) | 倍 |
| | `dividend_rate` | 股息率 | 数值（与 `features_daily` 一致） |
| **财务质量** | `revenue_ttm` | 营业收入 (TTM) | 元 (CNY) |
| | `net_profit_ttm` | 净利润 (TTM) | 元 (CNY) |
| | `annual_net_profit` | 年化净利润 | 元 (CNY) |
| | `equity` | 净资产 | 元 (CNY) |
| **量价技术** | `pct_change` | 日涨跌幅 | 数值（T-1 日收盘口径） |
| | `ma_gap_5` / `ma_gap_20` | 5 日 / 20 日均线偏离 | 比率 |
| | `rsi_14` | 14 日 RSI | 0 - 100 |
| | `kdj_j` | KDJ-J 值 | 数值 |
| | `macd_hist` | MACD 柱状值 | 数值 |
| | `vol_std_20` / `vol_std_60` | 20 日 / 60 日波动率 | 比率 |
| | `vol_atr_14` | 14 日 ATR | 数值 |
| | `beta_20` | 20 日 Beta | 数值 |
| | `vol_to_ma5` | 成交量相对 5 日均量比 | 倍 |
| **行业与标记** | `industry_name` | 所属行业名称 | 字符串 |
| | `in_hs300` | 是否沪深300成分股 | `0` / `1` |
| | `is_hsgt` | 是否陆股通标的 | `0` / `1` |
| | `is_margin` | 是否融资融券标的 | `0` / `1` |

> [!TIP]
> 1. `features_daily` **不包含** `roe`、`listed_days`、`idx_zz1000` 等字段；2026-09 起新增的部分列在 parquet 中以字符串存储，`FundamentalAligner` 在执行 `<=` / `>=` 或命中 `_NUMERIC_STRING_COLUMNS` 时会自动调用 `pd.to_numeric` 转换，无需手工转类型。
> 2. 编写 `f_` 参数前请务必确认单位：例如 `total_mv` / `float_mv` / `revenue_ttm` / `net_profit_ttm` 为**元**，而 `total_cap_yi` / `float_mv_yi` 为**亿元**。

---

## 4. 策略模板示例

### 4.1 价值成长策略 (Value Growth)
与内置模板 `strategy_templates/value_growth.py` 一致：在 Top-K 选股基础上叠加市值、PE/PB/PS 估值以及 TTM 营收、净利润经营质量过滤。

```python
STRATEGY_CONFIG = {
    "class": "RedisRecordingStrategy",
    "kwargs": {
        "signal": "<PRED>",
        "topk": 30,
        "n_drop": 5,

        # --- 基本面过滤参数 (自动识别 f_ 前缀) ---
        "f_total_mv_min": 1e9,         # 总市值下限 10 亿元
        "f_total_mv_max": 5e10,        # 总市值上限 500 亿元
        "f_float_mv_min": 5e8,         # 流通市值下限 5 亿元
        "f_pe_ttm_min": 0.0,           # 排除负 PE 标的
        "f_pe_ttm_max": 25,            # PE(TTM) <= 25
        "f_pb_max": 3.5,               # PB <= 3.5
        "f_ps_ttm_max": 6.0,           # PS(TTM) <= 6.0
        "f_net_profit_ttm_min": 5e7,   # TTM 净利润 >= 5000 万元
        "f_revenue_ttm_min": 5e8,      # TTM 营收 >= 5 亿元
    }
}
```

### 4.2 行业与成分股专注策略 (Industry & Universe Filter)
只在沪深300成分股且属于指定行业的标的中选股（行业名称需与 `features_daily.industry_name` 实际取值一致）：

```python
STRATEGY_CONFIG = {
    "class": "RedisRecordingStrategy",
    "kwargs": {
        "signal": "<PRED>",
        "topk": 10,
        "n_drop": 3,

        # --- 行业与指数成分过滤 ---
        "f_industry_name_in": ["医药生物", "电子"],
        "f_in_hs300": 1,               # 仅限沪深300成分股
        "f_total_mv_min": 5e9,         # 总市值 >= 50 亿元
    }
}
```

---

## 5. 底层保障机制

### 5.1 统一数据读取（直读 QuantDB `features_daily`）
`FundamentalAligner`（`backend/shared/fundamental_aligner.py`）不再依赖任何独立 parquet 同步脚本，而是直接通过 `QuantDBDataHub.get_instance().fetch_latest_rows("qdb_features_daily", symbols, dt=dt_int, lookback=250, columns=needed_columns)` 按交易日与所需列读取特征快照：
- **按列裁剪**：只查询本次 `constraints` 实际涉及的列，避免加载无关特征。
- **向前容错回看**：当回测早期个别交易日缺少分区时，最多向前自动回看 `LOOKBACK_DAYS = 250` 个交易日取最近可用快照，避免误清空组合。

### 5.2 新鲜度校验 (Freshness Guard)
基本面对齐数据直接来源于 QuantDB `features_daily` 分区（`6_ml_datasets/features_daily/dt=YYYYMMDD/data.parquet`），跟随每日数据同步更新即为最新：
- 请确保每日市场数据同步任务正常运行，使 `features_daily` 覆盖至最近交易日。
- 回测与实盘共享同一套读取逻辑与代码归一化口径（统一使用 `StockCodeUtil.normalize` 后缀式）。

### 5.3 有界缓存与内存控制
为避免长期回测无限占用 worker 内存，`FundamentalAligner` 采用**最多 16 个查询 key 的有界快照缓存**（`self._feature_snapshot_cache`，key 为 `(dt_int, frozenset(suffix_symbols), frozenset(needed_columns))`）：
- 命中同一交易日、标的集合与字段集合时直接复用缓存 DataFrame；
- 缓存条目达到上限（16）时自动清空重建，不再全量驻留内存。

---

## 6. 常见问题 (FAQ)

**Q: 我填了 `f_*` 参数但是没生效？**  
A: 请检查 QuantDB `features_daily` 中是否存在对应的基础列名（如 `total_mv`、`float_mv`、`pe_ttm`、`pb`、`ps_ttm`、`net_profit_ttm`、`revenue_ttm`、`in_hs300`、`industry_name` 等）。缺失的列会被 `fundamental_aligner.filter_instruments` 记录一条 Warning 并**静默跳过**（不报错也不生效）。特别注意：`features_daily` 不包含 `roe`、`listed_days`、`idx_zz1000` 等字段。

**Q: 盘中实时涨幅或自定义动态过滤能用 `f_` 参数吗？应该写在哪里？**  
A: `f_` 参数仅适用于 `features_daily` 中的日频/低频因子（估值、市值、财务、行业等，且回测使用 T-1 日快照）。如需自定义动态过滤或调分逻辑，需区分策略基类：
- **`TopkDropoutStrategy` / `RedisRecordingStrategy` 子类**：框架**从不调用** `generate_target_weight_position`。其 `f_*` 过滤在 `generate_trade_decision` 内通过 `_fundamental_filtered_signal` 代理信号完成；如需在选股前自定义调分或过滤，请覆写 `_adjust_signal(self, score, ref_date)` 钩子（`ref_date` 为上一交易日）。
- **`WeightStrategyBase` / `RedisWeightStrategy` 子类**：框架会在调仓时调用 `generate_target_weight_position(self, score, current, trade_exchange, ...)`，可将自定义权重或过滤逻辑写在该方法中。

**Q: 如果本地 QuantDB 不可用或当日无快照会怎样？**  
A: 当 `QuantDBDataHub` 不可用或查询结果为空时，`FundamentalAligner.filter_instruments` 会直接放行全部候选股票，不会导致回测或实盘进程崩溃。

---
*QuantMind 研发团队 - 2026.12 更新*
