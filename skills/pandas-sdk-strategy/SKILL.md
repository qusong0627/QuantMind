---
name: pandas-sdk-strategy
description: "pandas SDK 策略编写与托管 — 用 generate(ctx,data) 信号表或 setup/on_bar/on_universe 事件流写 A 股策略，目标权重表规范、ctx 数据 API、快照声明、静态安全门、回测与模拟盘托管。在 Claude Code / 本地 AI Agent 中让 AI 写 pandas 策略、做事件回测、启动模拟盘托管时使用。触发词：pandas策略、generate策略、on_bar、事件策略、信号表、目标权重、策略托管、setup策略、SDK策略"
---

> ## ⚙️ 运行环境契约（最高优先级，先于本文其余内容执行）
>
> 本技能可在 **Claude Code / 本地 AI Agent 或宿主机环境**中运行。执行前先探测环境（`which docker`、API 连通性），并遵守以下映射规则：
>
> 1. **后端 API 地址**：宿主机默认用 `http://127.0.0.1:8000`；容器网络内用 `http://quantmind-api:8000`（API 容器名与 docker 网络别名均为 `quantmind-api`；engine=`quantmind-engine`、trade=`quantmind-trade`、stream=`quantmind-stream`；**没有** `quantmind` 容器/别名）。在容器网络环境下，正文中出现的 `127.0.0.1:8000`、`localhost:800x` 自动替换为 `http://quantmind-api:8000`。
> 2. **取数与重依赖脚本执行**：凡 import 了 `pandas / duckdb / psycopg2 / numpy / sqlalchemy` 等重依赖或 `backend` 包的脚本，**必须在对应业务容器内执行**（本地宿主环境通常无这些依赖；管理台/API 脚本用 `quantmind-api`，引擎/回测/因子脚本用 `quantmind-engine`）：
>    ```bash
>    docker cp <脚本路径> quantmind-api:/tmp/<脚本名> && docker exec -w /app quantmind-api python3 /tmp/<脚本名> <参数>
>    ```
>    脚本源：宿主机 repo `skills/<name>/scripts/` 或挂载目录 `/quantmind/skills/<name>/scripts/`，按需 `docker cp` 到容器 `/tmp` 或 `/app/scripts/`；纯标准库脚本（无重依赖）可在本地直接跑。注意：compose 只把仓库根目录 `./scripts` 挂载到容器 `/app/scripts`，`skills/.../scripts/` **不会**自动出现在容器内；需要时先 `docker cp` 到 `/app/scripts/` 或 `/tmp` 再执行。
> 3. **报告落盘**：股票报告页可见的 MD/PDF 报告，直接写 `/data/reports/trading_agents/{市场或类别}/{股票名}/`（写到共享的 `/data` 挂载即可，**直接写文件落盘，不要只留在 `/tmp`**）；过程数据 facts 写 `/data/reports/<类别>/`（`/data` 可写）。
> 4. **MD → PDF 转换（按优先级降级）**：
>    ① `docker exec -w /app quantmind-api python3 backend/scripts/md_to_pdf_report.py <输入.md> <输出.pdf>`（研报级排版，首选）；
>    ② docker 不可用时，若本机已具备 `reportlab` 与中文字体，可直接运行仓库内同一脚本 `python3 backend/scripts/md_to_pdf_report.py <输入.md> <输出.pdf>`；
>    ③ 以上都不可用则只交付 MD，并明确告知用户 PDF 未能生成及原因。
> 5. 本文中的 `~/.claude`、`cp -r ... ~/.claude/skills` 等说明仅适用于本地 Claude Code 维护者安装技能，运行任务时无需执行。

# pandas SDK 策略技能

pandas SDK 是本系统 A 股策略的**可移植协议**：同一份代码跑事件回测（Strategy Lab 引擎）与模拟盘托管（trade 沙箱 tick），无需 Qlib `model`。判定器只看源码 AST，不执行代码（`backend/shared/strategy_runtime/protocol.py::classify_strategy_protocol`）。

## 0. 三协议一句话判定

| 顶层特征 | kind | 用途 |
|---|---|---|
| `def generate(ctx, data)` | `pandas_signal` | 信号表策略（推荐，回测/托管通用） |
| `def setup` + `def on_bar`/`def on_universe` | `pandas_event` | 事件流策略（Strategy Lab 标准） |
| `def on_tick` | `sandbox_sdk` | 墙钟槽复杂策略（仅模拟盘，见 §5） |
| `STRATEGY_CONFIG` 白名单类 | `topk_config` | 原生 TopK（不是 pandas，走 Qlib 模板链路） |
| `generate_trade_decision`/自定义类 | `qlib` | Qlib 策略（需要 model，走回测链路） |
| 仅 `generate_batch` 无 `generate` | `unsupported` | 直接拒绝 |

`resolve_simulation_runtime(code, engine)`（`backend/shared/strategy_config.py`）：`engine=pandas` 只接受三 pandas 协议（`pandas_signal` / `pandas_event` / `sandbox_sdk`），`engine=qlib` 只接受 qlib；`topk_config` 源码里声明任何回调会被拒（防静默降级）。

> **总开关**：回测/执行侧 pandas 引擎受 `PANDAS_BACKTEST_ENABLED` 控制（compose `x-env-common` 默认为 `"true"`；代码缺省视为 false，未开启时报 `PANDAS_ENGINE_DISABLED`）。`generate_batch` 向量化路径另受 `PANDAS_BACKTEST_VECTORIZED_ENABLED` 控制（compose 默认 `"false"`）。

## 1. pandas_signal：`generate(ctx, data) -> 目标权重表`

最小可运行（`backend/tests/verification/samples/generate_target.py:7-22`）：

```python
def initialize(ctx):
    ctx.universe = ["600036.SH"]
    ctx.max_gross = 0.6
    ctx.max_position_per_stock = 0.6

def generate(ctx, data):
    import pandas as pd
    history = data.history("600036.SH", n=1, fields=["close"])
    close = float(history.iloc[-1]["close"])
    ctx.log(f"hfq_close={close}")
    day = data.signal_date.strftime("%Y-%m-%d")
    if day == "2024-01-02":
        return pd.DataFrame({"symbol": ["600036.SH"], "target_weight": [0.4]})
    return pd.DataFrame(columns=["symbol", "target_weight"])
```

规则（`container_worker.py::_execute_unified_tick`、`pandas_engine.py` 的 `generate` 执行分支）：

- `generate` 必须同步（`async def` 两边都拒）；可选 `initialize(ctx)`/`setup(ctx)` 只跑一次，**里面禁止下单**（`ctx._drain_orders()` 非空即 `ValueError`）。
- `data` 是 `MarketSlice`：`signal_date`（pd.Timestamp）、`universe`（已排序后缀式元组）、`bars`（当日快照）、`history(symbol, n=20, field/fields)`、`financial(symbol, statement)`——全部按 `today=signal_date` 强制 PIT，无未来函数。
- **返回值必须是 `pd.DataFrame`**，列只允许 `symbol / target_weight / score / target_qty / reason / trade_date`，必填 `symbol + target_weight`（`backend/shared/strategy_runtime/targets.py::validate_target_frame`）：
  - `target_qty` 在 pandas 两条路径**被禁**（用权重表达）；
  - `symbol` 后缀式 `^\d{6}\.(SH|SZ|BJ)$`，且实盘要求属于 `universe`、`trade_date == signal_date`；
  - `target_weight` 有限数 ∈ [0,1]，单日 gross ≤ `max_gross`，单股 ≤ `max_position_per_stock`，正权重个数 ≤ `max_positions`；
  - 空表（有列无行）合法 = 清仓；实盘持仓中被省略的标的自动补 `target_weight=0`（经纸面券商平仓）。
- `generate` 内**禁止 `ctx.buy/sell`**（`pandas_engine.py` 与 `container_worker.py::_execute_unified_tick` 直接抛错）：signal 路径只返回表。
- 可选向量加速：伴生 `def generate_batch(data, config)`（签名必须恰好 `(data, config)`，返回含 `trade_date` 列的 DataFrame），需 `PANDAS_BACKTEST_ENABLED=true` 且 `PANDAS_BACKTEST_VECTORIZED_ENABLED=true`，且源码不能同时带 `initialize/setup/on_bar/on_universe/on_tick/on_finish` 等状态/事件回调。

## 2. pandas_event：`setup + on_bar / on_universe`

最小可运行（`backend/tests/verification/samples/setup_on_bar.py:7-19`）：

```python
def setup(ctx):
    ctx.universe = ["600036.SH"]  # 或 "csi300" + ctx.stock_pool="pool:csi1000"（交集）
    ctx.start = "2024-01-02"
    ctx.end = "2024-01-10"
    ctx.cash = 1_000_000
    ctx.engine = "pandas"
    ctx.commission = 0.0003
    ctx.slippage = 0.0005
    ctx.max_position_per_stock = 0.6
    ctx.max_positions = 10

def on_bar(ctx, bar):
    ctx.log(f"hfq_close={float(bar.close)}")
    if str(bar.date)[:10] == "2024-01-02":
        ctx.buy(bar.symbol, weight=0.4)
    elif ctx.position(bar.symbol).qty > 0:
        ctx.sell(bar.symbol, all=True)
```

规则：

- `setup(ctx)` 必填；回测里 `setup` 期间无行情（碰数据即 `RuntimeError`）；`on_universe(ctx, date, snapshot)` 与 `on_bar(ctx, bar)` 至少其一；全部必须同步。
- `Bar` 字段（`strategy_lab/sdk/bar.py`）：`symbol/date/open/high/low/close/volume/adj_close`（实盘 `adj_close=close`）+ `bar.feature(name)`；`snapshot` 是当日 OHLCV 深拷贝。
- 下单用 intent（`strategy_lab/sdk/context.py` 的 `Context.buy/sell/set_position/set_target_holdings`）：`buy(symbol, weight|qty)` 二选一；`sell(symbol, weight|qty|all=True)`；`set_position(symbol, weight∈[0,1])`；`set_target_holdings(symbols, weight="equal")` 仅等权。pandas 下超 `max_position_per_stock`/`max_positions` 直接拒单。
- **实盘托管禁止风控 intent**（`container_worker.py::_context_intent_signals`）：`set_stop_loss/set_take_profit/...` 在回测 event 路径可用，进托管 tick 会抛错——止损逻辑自己用 `on_bar` 比较实现。
- 实盘转换（`container_worker.py::_context_intent_signals`）：`weight` 按可信报价×权益折算、`qty` 按手取整、卖按可用量封顶、`qty≤0` 静默丢弃；intent 的 symbol 必须在 `universe` 内。

## 3. ctx 数据 API 与代码口径

- 读数：`ctx.history(symbol, n, field/fields)`、`ctx.feature(symbol, name)`、`ctx.financial(symbol, statement, fields)`、`ctx.snapshot(date, symbols)`、`ctx.benchmark_history(n)`、`ctx.list_features()`（`strategy_lab/sdk/context.py` 的 `Context` 方法）。
- **股票代码**：全局统一**后缀式** `600036.SH`（SDK 层 `universe/buy/sell/history/feature`、直接读 QuantDB parquet、PG、Redis 均后缀式，入库自动 `to_suffix`）；Qlib 内部小写 `sh600036` 仅边界调用 `StockCodeUtil.to_qlib()` 转换。禁止手写切片。
- 费率默认（`strategy_runtime/ashare_defaults.py::pandas_execution_defaults`）：pandas 路径 `commission=0.0003（最低5元）/ stamp_duty=0.0005仅卖出 / transfer_fee=0.00001 / slippage=5bps / deal_price=close / initial_capital=1_000_000`；回测强制 `signal_lag_days=1`。Qlib 路径另用其默认（`deal_price=open`、`commission=0.00025`、初始资金 1 亿）。

## 4. 快照声明（托管必需）与用量上限

托管 tick 的数据快照靠**静态声明**预备，源码里必须写字面量（`trade/sandbox/sdk_snapshot.py`）：

- 顶层字面量 `SDK_CONFIG = {"symbols": [...], "history_bars": 160, "model_top_n": 50, "interval_seconds": 60, "window_seconds": 90, "schedule_times": [...]}`；范围 `history_bars 1-250 / symbols≤100 / schedule_times≤8`（须在 09:30-11:30 / 13:00-15:00 内）。
- `setup/initialize` 里的 `ctx.universe/stock_pool/benchmark` 必须字面量；`data.history(n=...)` 的 `n` 必须是字面 int 且 ≤ `history_bars`，否则静态拒绝（`validate_snapshot_history_requests`）。
- pandas/qlib 常驻快照默认给 160-bar（无声明也有）；`universe` 解析 = `ctx.universe ∩ 池快照 ∩ SDK_CONFIG.symbols`，超 600 拒。
- 硬限额：源码 ≤256KiB；单 tick 输出 ≤4MiB；state JSON 往返 ≤512KiB。**统一 pandas/qlib 托管路径只受输出 4MiB / state 512KiB 限制**（不套用旧 100 order/100 条 log 上限）。
- **旧 `sandbox_sdk`（`on_tick` / `SimulationTickContext`）另有上限**：单 tick 信号 ≥100 抛错、log 最多 100 条（每条截断 2000 字）；见 §5。

## 5. sandbox_sdk（on_tick，复杂策略专用）

仅模拟盘墙钟槽用（`docs/simulation_complex_strategy_sdk.md`）：

```python
SDK_CONFIG = {"history_bars": 5, "symbols": ["600036.SH"]}

def setup(ctx):
    ctx.state['bought'] = {}  # 只放 JSON，禁全局对象；禁止下单

def on_tick(ctx):
    frame = ctx.history("600036.SH", n=1)  # 前交易日及以前后复权 OHLCV
    if not ctx.is_trading_day:
        return
    if ctx.trade_date == "2024-01-02":
        ctx.order_target_percent("600036.SH", 0.4)
    else:
        ctx.order_target_percent("600036.SH", 0.0)
```

`ctx.order(symbol,qty,price,side)` / `ctx.get_fills()`（以 `trade_id` 认成交）；`state` 仅 JSON。此路径由 `SimulationTickContext` 承载：单 tick 最多 100 条信号（超出抛错）、最多 100 条 log（每条 ≤2000 字）；state 仍 ≤512KiB、输出 ≤4MiB。回测不走这条路——要回测先用 §1/§2 协议验证逻辑。

## 6. 静态安全门（写代码前必读）

`backend/shared/user_code_ast.py` + `backend/shared/user_code_sandbox.py::isolated_options`（user 65534、read_only、无网、cap_drop ALL、cpu_period 100000 / cpu_quota 100000=1 CPU；内存 `USER_CODE_MEMORY_LIMIT`：compose 默认 **8g**，代码内部缺省 2g；模拟盘 `SIMULATION_MEMORY_LIMIT` 默认 **512m** 且 `cpu_quota=50000`=0.5 CPU）：

- import 白名单：`numpy/pandas/scipy/math/statistics/itertools/functools/collections/datetime/json/re/typing/talib/qlib/qm` 等；**禁 `os/sys/subprocess/socket/open/exec/eval/compile/__import__/getattr/input`**（`open` 一律禁，用 ctx 读数 API 替代）。
- 禁 `__class__/__dict__` 等反射属性与相对 import；`async def setup/on_bar/...` 拒；策略碰 `backend` 私有属性（`_provider/._private`）即 `UNSCOPED_BACKTEST_DATA_ACCESS`。
- Hosted `qm.qdb` 被换成受限版：仅 `history(symbols, signal_date, bars)`（截断 signal_date、限 universe）与 `day_bar`，其余 `PermissionError`。

## 7. 实战流程

1. **选协议**：能表达成目标权重 → §1 `generate`（最推荐，可移植）；要逐笔控制 → §2 事件流；要墙钟定时 → §5。
2. **写代码**：按 §1/§2 最小示例起手，`initialize/setup` 只配参数不下单，`history(n=...)` 用字面量且 ≤ `history_bars`。
3. **落库**：`POST /api/v1/strategies`（`name` 必填，`code` 放源码，调参放 `parameters`；参考 [[ai-ide-strategy-writing]] §5）。
4. **回测**：走 [[backtest-center]]；pandas 策略 `engine="pandas"`，先确认 `resolve_simulation_runtime` 返回 `pandas_signal/pandas_event`。
5. **托管**：策略需已保存（`strategy_id` 数字）；`POST /api/v1/simulation/runtime/start`，请求体（JSON 或 form）必须带 `slot`（1–5 整数，**必填不回落 1**）、`strategy_id`、`trading_mode=SIMULATION`（当前仅支持模拟盘），可选 `engine=pandas`：
   ```bash
   curl -s -X POST -H "$AUTH" -H "$CT" "$BASE/api/v1/simulation/runtime/start" \
     -d '{"strategy_id":"123","slot":1,"trading_mode":"SIMULATION","engine":"pandas"}'
   ```
   `engine=pandas` 只接受三 pandas 协议（`unsupported/invalid` 或无对应协议直接 **422**；`qlib` 协议传 `engine=pandas` 同样返回 **422** `runtime qlib cannot use the pandas engine`）；非 SIMULATION 模式返回 400。启动后看 `/api/v1/simulation/runtime/status` + 实时交易记录。
6. **排障**：tick 失败看沙箱 `result.json` 的 `error+traceback`；`ValueError/TargetWeightError` 是最常见的目标表/下单违规，对照 §1/§2 改。

## 8. 相关技能

- **[[ai-ide-strategy-writing]]** — Qlib 模板策略（`STRATEGY_CONFIG` 白名单类）与 AI-IDE 执行
- **[[backtest-center]]** — 完整回测（向量加速/对比/优化）
- **[[simulation-trading]]** — 模拟盘 REST（账户/委托/成交/启停）与资金快照口径

## 9. 常见问题

| 现象 | 处理 |
|---|---|
| `generate must return a target table and cannot submit intents` | signal 路径调了 `ctx.buy/sell`，改返回 DataFrame（§1） |
| `risk-rule intents are not supported` | 托管 tick 用了 `set_stop_loss` 等，改 `on_bar` 自实现（§2） |
| `increase history_bars up to 250` | `history(n)` 超出 `SDK_CONFIG.history_bars`，调大声明（§4） |
| `strategy_runtime_changed_since_activation` | 启动后改了源码，先停再用新代码启动 |
| `runtime qlib cannot use the pandas engine`（422） | Qlib 策略（含自定义类）传了 `engine=pandas`，改 `engine=qlib` 或换 pandas 协议 |
| `pandas backtests are disabled` / `PANDAS_ENGINE_DISABLED` | 服务端未开 `PANDAS_BACKTEST_ENABLED`（compose 默认为 true） |
| 空表返回但没清仓 | 检查列名是否为 `symbol/target_weight`，空表要有列无行 |
| `UNSCOPED_BACKTEST_DATA_ACCESS` | 碰了 `ctx._provider` 等私有属性或 `import qm` 越权，改公开 API（§6） |
| 回测 universe 查空 | 先查代码格式：SDK 层统一后缀式（§3） |
