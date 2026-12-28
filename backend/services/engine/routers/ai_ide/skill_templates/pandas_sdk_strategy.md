用途：统一 Pandas 引擎 SDK 策略（generate 信号表 / setup+on_bar/on_universe 事件流 / on_tick 墙钟槽），AI-IDE 与回测中心已统一复用 container_runner.py（QUANTDB_READ_BACKEND=parquet），同一份代码可在 AI-IDE / 回测 / 回放 / 模拟盘四端运行。

协议判定（只看顶层 def）：
1) def generate(ctx, data) -> pandas_signal；2) def setup + on_bar/on_universe -> pandas_event；
3) def on_tick -> sandbox_sdk（仅模拟盘）；STRATEGY_CONFIG 白名单类 -> topk_config（非 pandas）；
generate_trade_decision/自定义类 -> qlib。engine=pandas 只接受前三者。

pandas_signal 强制约束：
1) generate 必须同步（禁 async），可选 initialize/setup 只跑一次且禁止下单。
2) data 是 MarketSlice：signal_date/universe(后缀式)/bars/history(symbol,n,field)/financial(symbol,statement)/dataset(name,fields)，全部按 today=signal_date，无未来函数。
3) generate 内禁止 ctx.buy/sell，只返回 pd.DataFrame，列仅允许 symbol/target_weight/score/reason/trade_date，必填 symbol+target_weight。
4) target_qty 在 pandas 路径被禁；symbol 须 ^\d{6}\.(SH|SZ|BJ)$ 且属于 universe；target_weight 有限数∈[0,1]；单日 gross≤max_gross；单股≤max_position_per_stock；正权重个数≤max_positions。
5) 空表（有列无行）合法=清仓。
骨架：
```python
def initialize(ctx):
    ctx.universe = ["600036.SH"]
    ctx.max_gross = 0.6
    ctx.max_position_per_stock = 0.6
def generate(ctx, data):
    import pandas as pd
    close = float(data.history("600036.SH", n=1, fields=["close"]).iloc[-1]["close"])
    day = data.signal_date.strftime("%Y-%m-%d")
    if day == "2024-01-02":
        return pd.DataFrame({"symbol": ["600036.SH"], "target_weight": [0.4]})
    return pd.DataFrame(columns=["symbol", "target_weight"])
```

pandas_event 强制约束：
1) setup(ctx) 必填（配 universe/start/end/cash/engine="pandas"/费率/仓位上限），setup 内无行情。
   按 ctx.mode 自动过滤专属参数并记录至 ctx.ignored_params：回测专属（start/end/cash/benchmark/commission/slippage/tax_sell/transfer_fee/deal_price/engine）在回放/模拟盘自动忽略；模拟盘专属（rebalance_time/live_quote）在回测自动忽略。
2) 全部同步回调；on_bar(ctx, bar) 按标的逐根触发（Bar 字段 symbol/date/open/high/low/close/volume/adj_close）；on_universe(ctx, date, snapshot) 按交易日截面触发（推荐多股选股/模型策略使用）。
3) **模型预测分（<PRED>）自动注入**：当运行上下文关联了属主授权模型时，运行时会在调用 on_universe(ctx, date, snapshot) 前，严格按 signal_date == today（T-1 出分、T 日成交）把预测分写入 snapshot["score"]（兼容 pred.parquet/pred.pkl，signal_meta.source="model_pred_file"，pit_verified=False）。策略优先读取 snapshot["score"] 即可零改动接通模型分。
4) 下单用 intent：buy(symbol,weight|qty)/sell(symbol,weight|qty|all=True)/set_position(symbol,weight)/set_target_holdings(symbols)；单笔 buy(weight=...) 超 max_position_per_stock 或持仓数超 max_positions 会报错（分数加权仓位需相应放宽 max_position_per_stock，如 0.25）。
5) 跨日状态统一写入纯 JSON 的 ctx.state（<=512KiB，禁止 NaN/set/Timestamp）；禁止使用任何 `_` 开头私有属性（dispatch AST 门禁会拦截 self._x）。
6) 实盘托管禁止 set_stop_loss/set_take_profit 等风控 intent，止损/T+N 到期用 on_universe/on_bar 结合 ctx.state 自实现。
7) 全市场（all_a）性能建议：排除 .BJ 以对齐模型推理股票池；先用全市场 snapshot["score"] 算 std 与门槛，仅对可能入选的候选股（如 <=200 只 + 持仓）拉 history(n<=160)，不要每天对 5000+ 只做周线重采样；全市场受 QDB_MAX_ESTIMATED_ROWS=2000000 约束（建议 1 年区间）。
on_universe 骨架：
```python
def setup(ctx):
    ctx.universe = "csi300"  # 内置池写 csi300（不要写 hs300）或 all_a
    ctx.start = "2026-01-01"; ctx.end = "2026-12-18"; ctx.cash = 1_000_000
    ctx.benchmark = "000300.SH"
    ctx.engine = "pandas"
    ctx.max_positions = 20
    ctx.max_position_per_stock = 0.25
    ctx.rebalance_time = "09:35"  # 回测模式下自动忽略

def on_universe(ctx, date, snapshot):
    syms = [str(s) for s in snapshot.index if not str(s).endswith(".BJ")]
    if "score" not in snapshot.columns or not syms:
        return
    scores = snapshot["score"].reindex(syms).dropna().sort_values(ascending=False)
    # 候选集裁剪后再拉 history(n<=160) 算趋势/指标
    for code in scores.head(4).index:
        if ctx.position(code).qty == 0 and ctx.is_tradable(code):
            ctx.buy(str(code), weight=0.05)
```

数据与快照：
1) 读数只用 ctx.history/feature/financial/snapshot/benchmark_history/dataset 或 data.dataset(name,fields)；代码统一后缀式（600036.SH），拿不准用 StockCodeUtil.to_suffix。
   内置股票池白名单仅限：all_a / csi300 / csi500 / csi800 / csi1000 / sse50 / gem / star / etf（非 TopK 自定义策略默认 require_full_coverage=False，缺数据股票自动跳过）。
   两级数据字典（backend/shared/quantdb_backtest_dictionary.json）：先指定第一级数据集名，再指定第二级注册字段（如 data.dataset("l1_factors", ["turn_5", "vol_std_5"])）；不同数据集同名字段口径可能不同，财务表自动按 m_anntime<=signal_date 防未来函数。
2) 托管快照靠静态声明：顶层字面量 SDK_CONFIG={"symbols":[...],"history_bars":160}；模拟盘 history(n) 硬上限 n<=160（约 32 周，可覆盖周线 MA26 + 4 周斜率）；setup 内 universe/stock_pool/benchmark 必须字面量。
3) 费率默认 commission=0.0003(最低5元)/stamp_duty=0.0005仅卖/transfer_fee=0.00001/slippage=5bps/deal_price=close；回测强制 signal_lag_days=1。

静态安全门（违者沙箱直接拒）：
禁 import os/sys/subprocess/socket/qm.qdb/backend/open/exec/eval/compile/__import__/getattr/input；禁相对 import、星号导入与 async 回调；禁碰任何 `_` 开头私有属性（含 ctx._provider、self._x）；源码≤256KiB；单 tick 输出≤4MiB（回测 result.json≤16MiB，tmpfs 输出卷 32MiB）。

托管：策略先落库（数字 strategy_id），engine=pandas 启动；sandbox_sdk(on_tick) 仅模拟盘，需 SDK_CONFIG schedule_times（09:30-11:30/13:00-15:00 内）。
