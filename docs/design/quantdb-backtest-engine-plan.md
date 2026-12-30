# QuantDB Parquet 固定池日频回测

更新日期 2026-12-28 · `beta` 固定池日频与 TopK 双跑

## OSS 沙箱部署

首次启用 Pandas 回测时，在部署主机的仓库根目录构建独立沙箱镜像。

```bash
docker build -f docker/Dockerfile.sandbox -t quantmind-sandbox:latest .
docker compose up -d --no-build quantmind celery-worker celery-beat
```

`STRATEGY_RUNTIME_IMAGE` 可指定本机已有的沙箱镜像。Celery 将 Pandas 任务派发
给 engine，由 engine 启动断网容器并以只读方式挂载 QuantDB。沙箱将进度和结果写入
任务的输出目录，由 engine 收回。

## 各入口统一执行约定

- 快速回测的标准 TopK 开盘请求默认走 `auto`，跟随服务端路由。收盘、VWAP 和 Pandas 专属模板使用 Pandas。自定义源码按协议识别。显式指定引擎时保持选择，协议冲突报错。MCP 可提交相同的 `quantdb_topk`、`template_params` 和费用字段。
- 自定义 Pandas 策略在入队前填充遗漏的默认值（100 万元、收盘、佣金 0.0003、最低 5 元、滑点 5 bp）。保留显式零值。AI-IDE 将准入时的仓位限制传给执行器。
- `on_universe` 绑定模型时，按会话双维属主验证并在执行前重新解析预测文件，客户端不可指定挂载路径。没有可用文件或整个信号期无池内有效分数则失败。离线预测显示“历史可用时点未验证”，和已核验批次、历史因子分开显示。
- 除权日以同一公司行动计算调整后昨收，供涨跌停、参考权益、调仓与止盈止损使用。不得读取当日收盘决定开盘交易。
- 宽松覆盖仅接受数据提供层明确记录的剔除，保留请求池、实际池、剔除原因及原始冻结模型摘要。按实际池排名，容量不足拒绝。严格模式继续要求完整覆盖。

## 第一阶段正确性约定

- 保留请求 URL、结果结构、信号冻结和标准 TopK 双跑口径。
- T 日决策至多使用上一交易日收盘信息。止盈止损、保证金检查和计息逐交易日运行，调仓间隔仅限制常规换仓。强制卖出或回补当日禁止反向重开。T 日成交按指定价格撮合，收盘后再估值。
- 多空试跑按信号日 QuantDB 两融分区名单限制新开空，不使用当日余额或未来名单。缺失名单不新开空，保留回补通道并记录缺口。模拟资格不代表有真实券源。空头持仓跨公司行动尚不支持，明确拒绝以免错计负债。
- 账户净值、统计和 SDK 共用自由现金加多头市值加冻结卖空款减空头市值。以昨日持仓和昨收按 ACT/365 计息。融券账户单独披露空头及冻结款，避免展示不含空头的后复权模拟曲线。
- 自适应漂移按原生模板的排名轮换规则，两个分数模板按全组合目标权重调仓，保留单票上限产生的现金。动态敞口对存量仓位生效。动量、基本面和动态参数按模板白名单透传，数据缺失不得静默取消筛选。
- 验收使用反事实收盘价、跨调仓日、空头浮动盈亏、模板参数和真实 Parquet 双跑。详见[测试修复单](../workorders/20261227_Pandas回测正确性_修复单.md)。

## 范围

首版面向 A 股固定股票池的日频多头回测。策略可通过 `generate(ctx, data)` 提交目标权重，或通过 `on_universe` / `on_bar` 管理有状态订单。验收使用收盘信号、下一交易日开盘成交。`TopkDropout` 的首轮兼容以同一份 QuantDB 日频因子分数验收。当前试跑可使用沪深全市场起点快照、历史指数成分或自定义固定池。逐期变更成分、分钟回测及其他内置策略留待后续阶段。

行情、因子、日频 ST、基准和公司行动通过 QuantDB Parquet 精确分区读取。信号用后复权行情，成交和账户估值用不复权行情。缺少必要的价格、ST 或公司行动证据时任务失败。沙箱使用现有的断网执行和只读行情挂载。Pandas 任务和结果查询可在未安装 `pyqlib` 的环境执行，沿用现有 Celery 队列、租约、计费、结果存储和双维属主约束。

数据集目录参见 [QuantDB 数据结构](../../skills/quantdb-data-structure/SKILL.md) 和 [QDB 数据集注册表](../../backend/shared/quantdb_reader.py)。策略可见的数据由回测上下文按信号时点和股票池约束。

## 提交和查询

- `POST /api/v1/qlib/backtest?async_mode=true` 接收 `engine=pandas`、`strategy_type=CustomStrategy`、日期、`deal_price=open` 和策略源码。固定股票池可来自策略初始化、请求或已授权股票池。`universe=all` 延续未指定的语义。
- `generate(ctx, data)` 返回 `None` 表示跳过当期调仓，返回空目标表表示清仓。`data.factors(fields, source="l1")` 按信号日读取池内因子。
- 日频事件策略可定义同步的 `on_order_result(ctx, result)`。它在当天策略决策前收到只读的成交或拒单结果，包括最后一日的结果。它可以更新策略状态，下单由策略决策回调完成。
- `GET /api/v1/qlib/results/{backtest_id}` 返回 `trades`、`order_results`、`account_curve`、净值和 `config.data_version.digest`。同一版本可传 `expected_data_digest` 重跑，输入证据不匹配时任务失败。两个新账本字段兼容旧结果，缺字段时返回空值。

### 固定池 TopK 双跑

- 同一提交接口可为 `TopkDropout` 显式传 `engine=qlib` 或 `engine=pandas`，并传 `quantdb_topk`，其中 `factor` 指定 L1 日频因子列，`symbols` 给定固定沪深股票池，`expected_signal_digest` 可锁定分数快照。两条路径只读取该股票池、所需日期及因子列。缺行、重复、非有限值或摘要变化时任务失败。
- 双跑固定使用前一交易日收盘后的分数和下一交易日开盘成交。区间首日无区间内前一交易日信号，最后一日仅成交和估值。候选池默认最多 6,000 只沪深股票，可通过 `QDB_MAX_UNIVERSE_SYMBOLS` 调低。最多持有 200 只，区间最长 367 个自然日，仍受数据读取总量约束。明确传入初始资金、佣金、最低佣金、印花税、过户费和滑点。两条路径使用相同的沪深过户费率、零最低过户费和零冲击系数。两个结果均记录使用的信号摘要。Qlib 日历要覆盖区间，且在两端各留一个相邻交易日。
- Pandas 标准多头 TopK 按 `topk`、`n_drop` 和 `rebalance_days` 决定换仓，按卖出后的可用现金分配买入额度，保留股不做等权再平衡。交易仍走共享 A 股撮合。模型信号、组合回放、动态仓位、杠杆与批量执行不属于首轮双跑。
- 对账报告先比同源排名与换仓，再比成交和拒单、费用、现金、持仓及净值。Qlib 的复权数量、价格和企业行为须按实际口径归因。缺失行情证据、未归因的账本差异或不完整的接口复验不算通过。

## 验收

### 前端兼容

- 现有提交、详情、历史、分页、导出及对比接口沿用原有路径与响应结构。结果详情及历史透传 `engine` 和 `price_basis`，客户端显示已知口径，缺失的老记录使用现有空值语义。Pandas 成交页沿用 `action`、`quantity`、`totalAmount` 和 `commission` 字段，数值取自不复权成交与实际费用。
- Pandas 回撤曲线沿用 `{date, drawdown}` 和小数口径。波动率使用相邻收盘权益收益的样本标准差乘以 `√252`。基准收益使用首末回测交易日实际存在的指数收盘价。信息比率使用配对的相邻交易日超额收益，至少需要五个样本，且跟踪误差大于零。缺失的基准交易日保留空值，指标不跨缺口拼接收益。
- 对比口径包含引擎和价格基础，存在差异时仅并列展示。对比响应保留指标键，Pandas 默认对比按该引擎已提供的指标核验，显式请求的指标仍参与完整性检查。既有回测记录保留已存指标。

### 历史时点、成交与模型试跑

- 全市场使用回测起点或之前的沪深日线分区冻结成分。命名指数使用起点或之前的历史成分快照，缺少历史快照时拒绝请求。自定义池使用提交时经属主校验的固定成员。历史 `data.dataset` 按信号日截断，静态快照须有历史日期证据。`data.dataset` 和 `data.factors` 禁止读取前瞻收益标签。
- TopK 的开盘、收盘和 VWAP 模式在数量计算与撮合时使用同一基准价格。Qlib 的固定池对账继续使用下一交易日开盘。
- 模型试跑传 `quantdb_topk.model_id` 和固定股票池。准入阶段只读取当前租户和用户名下带训练来源的 `ready` 或 `active` 模型，以及由前一交易日特征生成、在信号日北京时间 15:00 后至成交日 09:30 前完成的该模型预测批次。分数缺少时点、批次或有效股票不足时，在计费和入队前拒绝。历史批次最多 50 万行，离线预测最多 150 万行，冻结输入最多 16 MiB，结果记录训练任务、预测批次、时间和信号摘要。
- 同源模型对账先使用 `engine=pandas` 和 `deal_price=open`，再以同样参数提交 `engine=qlib`，并传入首跑结果的 `quantdb_topk.expected_signal_digest`。两个结果的模型、信号摘要、排名和换仓意图应一致。成交和账本差异须按成交和复权口径逐日归因。
- `PANDAS_MODEL_TOPK_PILOT_ENABLED` 默认关闭。回切验收时关闭开关，确认新的 Pandas 历史推理批次请求在计费和入队前被拒，已受理任务可以完成，离线预测及显式 Qlib 模型对账仍可提交并查询。

用 `backend/tests/verification/test_quantdb_daily_strategies.py` 复跑固定池截面选股和事件策略。样本根目录通过 `QM_QUANTDB_DAILY_ACCEPTANCE_ROOT` 指定，可选 `QM_QUANTDB_BACKTEST_REDIS_URL` 指向一次性本地 Redis。核对买卖、拒单、现金持仓、同版本复跑、公开接口结果查询以及跨用户和跨租户拒绝。生产发布单独安排。

本地验收选择 2026-11-02 至 2026-11-13 的平安银行和招商银行。抽查发现本机 QuantDB 的 2026-11-30 至 2026-12-11 部分日频特征分区无法读取数据页，包含这些分区的运行应报告数据缺口。

### TopK 同源对账样本

首轮双跑使用 2026-08-03 至 2026-08-18 的 8 只沪深股票，冻结 11 日 `turn_5` 分数，验证 12 个交易日的账本。验收脚本从同一批真实 Parquet 行情生成隔离的 Qlib 参考缓存，使用实际两条引擎，经现有 HTTP 入口和本地 Celery worker 执行。Pandas 在源码包子进程中运行，并显式禁止加载 Qlib。测试用本地消息队列、结果存储和鉴权夹具。

从仓库根目录复跑。环境需能导入 `pyqlib`、`fakeredis`、`reportlab` 和 `openpyxl`。

```powershell
$env:QM_QUANTDB_DAILY_ACCEPTANCE_ROOT = 'E:/QuantDB'
$env:QM_TOPK_AUDIT_DIR = Join-Path $env:TEMP 'qm-topk-audit'
python -m pytest -q --no-cov backend/tests/verification/test_quantdb_topk_reconciliation.py
```

输出包括冻结信号、请求和重跑参数、两条引擎的账本及逐笔和逐日差异。样本核查要求成交股数和方向一致，现金差异须由成交额及费用重建，净值差异还须与复权估值差异吻合。
