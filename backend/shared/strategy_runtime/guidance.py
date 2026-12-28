"""Public strategy authoring guidance, disclosed by topic section rather than per tool.

Single source of truth for MCP ``qm_guide(topic="backtest", section=...)``.
Security allowlists/denylists are imported directly from
``backend.shared.user_code_ast`` so documentation and runtime AST enforcement
never drift apart.
"""

from __future__ import annotations

from backend.shared.user_code_ast import (
    ALLOWED_MODULES,
    BANNED_CALLS,
    FORBIDDEN_ATTRS,
)

STRATEGY_GUIDANCE: dict[str, dict] = {
    "pandas_signal": {
        "title": "pandas_signal 信号表策略（主推，回测与模拟盘通用）",
        "protocol_detection": (
            "顶层定义同步函数 def generate(ctx, data) 即识别为 pandas_signal；"
            "可选定义 def initialize(ctx) 或 def setup(ctx) 做一次性参数初始化。"
        ),
        "entry_rules": [
            "generate(ctx, data) 与 initialize(ctx)/setup(ctx) 必须为同步 def，禁止 async def。",
            "initialize(ctx)/setup(ctx) 只跑一次，仅设置 ctx.universe / ctx.max_gross / ctx.max_position_per_stock / ctx.max_positions / ctx.state，禁止下单。",
            "generate(ctx, data) 返回目标持仓 pd.DataFrame。日频回测中返回 None 表示本期跳过调仓。该回调禁止调用 ctx.buy/sell/set_position/set_target_holdings。",
            "伴生向量化加速：可同时定义 def generate_batch(data, config) 返回含 trade_date 列的 DataFrame；但不能只写 generate_batch 而不写 generate（会被判为 unsupported）。",
        ],
        "data_api": {
            "signal_date": "pd.Timestamp，当前信号日（强制 PIT，无未来函数）",
            "universe": "tuple[str, ...]，已排序后缀式标的元组（如 ('600036.SH',)）",
            "bars": "当日行情快照",
            "history": "data.history(symbol, n=20, field=None, fields=None) -> 后复权 OHLCV/因子，截至 signal_date",
            "financial": "data.financial(symbol, statement, fields=None) -> PIT 财务数据",
            "dataset": "data.dataset(name, fields) -> 按两级 QuantDB 字典（backend/shared/quantdb_backtest_dictionary.json）读取任意已注册数据集与字段，截至 signal_date",
        },
        "return_contract": {
            "type": "pandas.DataFrame",
            "required_columns": ["symbol", "target_weight"],
            "allowed_columns": [
                "symbol",
                "target_weight",
                "score",
                "reason",
                "trade_date",
            ],
            "forbidden_columns": ["target_qty（pandas 路径禁用，须用 target_weight 表达）"],
            "constraints": [
                "symbol 必须为后缀式 ^\\d{6}\\.(SH|SZ|BJ)$，且实盘要求属于 universe。",
                "target_weight 为有限浮点数，范围 [0, 1]；单日总权重 <= max_gross；单股 <= max_position_per_stock；正权重股数 <= max_positions。",
                "空表 pd.DataFrame(columns=['symbol', 'target_weight']) 合法，语义为清仓；实盘持仓中被省略的标的自动按 target_weight=0 平仓。",
            ],
        },
        "minimal_template": (
            "def initialize(ctx):\n"
            "    ctx.universe = ['600036.SH', '000001.SZ']\n"
            "    ctx.max_gross = 0.8\n"
            "    ctx.max_position_per_stock = 0.5\n"
            "    ctx.max_positions = 10\n"
            "\n"
            "def generate(ctx, data):\n"
            "    import pandas as pd\n"
            "    rows = []\n"
            "    for sym in data.universe:\n"
            "        hist = data.history(sym, n=20, fields=['close'])\n"
            "        if len(hist) < 20:\n"
            "            continue\n"
            "        ma5 = float(hist['close'].tail(5).mean())\n"
            "        ma20 = float(hist['close'].mean())\n"
            "        if ma5 > ma20:\n"
            "            rows.append({'symbol': sym, 'target_weight': 0.4})\n"
            "    if not rows:\n"
            "        return pd.DataFrame(columns=['symbol', 'target_weight'])\n"
            "    return pd.DataFrame(rows)\n"
        ),
    },
    "pandas_event": {
        "title": "pandas_event 事件流策略（兼容 Strategy Lab，支持逐笔/状态控制）",
        "protocol_detection": (
            "顶层定义同步 def setup(ctx) 且定义 def on_bar(ctx, bar) 或 def on_universe(ctx, date, snapshot)，"
            "且无顶层 generate / on_tick。"
        ),
        "entry_rules": [
            "setup(ctx) 必填，用于配置 ctx.universe / ctx.start / ctx.end / ctx.cash / ctx.engine='pandas' / 费率 / 仓位上限；setup 期间无行情，禁止读数据或下单。回测专属与模拟盘专属参数会按 ctx.mode 自动过滤并记入 ctx.ignored_params。",
            "所有回调必须为同步 def。on_universe(ctx, date, snapshot) 会自动接收属主授权的 <PRED> 模型预测分 snapshot['score']（严格 T-1 出分、T 日成交，兼容 pred.parquet/pred.pkl，signal_meta.pit_verified=False）。",
            "跨日状态一律存入纯 JSON 的 ctx.state（<=512KiB，禁 NaN/set/Timestamp）；禁止访问任何 '_' 开头私有属性（含自定义类的 self._x）。",
            "内置股票池白名单仅限 all_a/csi300/csi500/csi800/csi1000/sse50/gem/star/etf（沪深300写 csi300，勿写 hs300）；非 TopK 自定义策略默认 require_full_coverage=False（缺数据自动跳过）；all_a 约 5589 只（建议排除 .BJ，1 年约 130 万行，注意 QDB_MAX_ESTIMATED_ROWS=2000000），全市场 on_universe 应先用 snapshot['score'] 裁剪候选集（如 <=200 只 + 持仓）再拉 history(n<=160)。",
            "日频回测可选 on_order_result(ctx, result)，在策略决策前接收委托结果，通过 result['status']、result['reason'] 和 result['order_reason'] 更新 ctx.state。下单与风控指令由策略决策阶段提交。",
            "模拟盘托管禁止使用 set_stop_loss / set_take_profit 等风控 intent，止损/T+N 到期需在 on_bar/on_universe 中结合 ctx.state 自行判断并下单。",
        ],
        "bar_and_ctx_api": {
            "bar_fields": [
                "symbol",
                "date",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "adj_close",
                "bar.feature(name)",
            ],
            "read_api": [
                "ctx.history(symbol, n, field/fields)",
                "ctx.feature(symbol, name)",
                "ctx.financial(symbol, statement, fields)",
                "ctx.dataset(name, fields)（两级 QuantDB 字典读取，按当前时点防穿越）",
                "ctx.snapshot(date, symbols)",
                "ctx.benchmark_history(n)",
                "ctx.position(symbol)",
            ],
            "order_intents": [
                "ctx.buy(symbol, weight=...) 或 ctx.buy(symbol, qty=...)",
                "ctx.sell(symbol, weight=... | qty=... | all=True)",
                "ctx.set_position(symbol, weight)",
                "ctx.set_target_holdings(symbols, weight='equal')",
            ],
        },
        "minimal_template": (
            "def setup(ctx):\n"
            "    ctx.universe = ['600036.SH']\n"
            "    ctx.start = '2024-01-02'\n"
            "    ctx.end = '2024-12-31'\n"
            "    ctx.cash = 1_000_000\n"
            "    ctx.engine = 'pandas'\n"
            "    ctx.max_position_per_stock = 0.6\n"
            "    ctx.max_positions = 10\n"
            "\n"
            "def on_bar(ctx, bar):\n"
            "    hist = ctx.history(bar.symbol, n=20, fields=['close'])\n"
            "    if len(hist) < 20:\n"
            "        return\n"
            "    ma5 = float(hist['close'].tail(5).mean())\n"
            "    ma20 = float(hist['close'].mean())\n"
            "    pos = ctx.position(bar.symbol)\n"
            "    if ma5 > ma20 and pos.qty == 0:\n"
            "        ctx.buy(bar.symbol, weight=0.4)\n"
            "    elif ma5 < ma20 and pos.qty > 0:\n"
            "        ctx.sell(bar.symbol, all=True)\n"
        ),
    },
    "qlib_config": {
        "title": "qlib_config 模型驱动策略（Qlib 回测 / 托管 TopK 配置）",
        "protocol_detection": (
            "通过顶层 STRATEGY_CONFIG 字典或 def get_strategy_config() 声明；"
            "白名单内置类识别为 topk_config，自定义 BaseStrategy 子类或 generate_trade_decision 识别为 qlib。"
        ),
        "rules": [
            "优先使用平台白名单类：RedisRecordingStrategy（默认首选，支持 f_ 因子硬过滤）、RedisTopkStrategy、RedisWeightStrategy、RedisStopLossStrategy、RedisAdvancedAlphaStrategy、RedisLongShortTopkStrategy（仅明确要求多空时）。",
            "module_path 仅作为配置字符串由平台加载（常用 backend.services.engine.qlib_app.utils.recording_strategy），策略源码禁止直接 import backend。",
            "使用模型预测打分时 kwargs['signal'] 必须为 '<PRED>'；kwargs 至少包含 topk、n_drop、rebalance_days、only_tradable。",
            "静态基本面/因子硬过滤优先使用 f_ 前缀参数（如 f_is_st_not、f_listed_days_min、f_pe_ttm_max），不要改写自定义 Python 过滤逻辑。",
            "选股池通过回测请求的 pool_id 指定，禁止在 kwargs 里手写成分股表。",
            "模拟盘默认拒绝自定义 Qlib 类（409）；需要模拟盘托管自定义逻辑请使用 pandas_signal 协议。",
        ],
        "minimal_template": (
            "def get_strategy_config():\n"
            "    return {\n"
            "        'class': 'RedisRecordingStrategy',\n"
            "        'module_path': 'backend.services.engine.qlib_app.utils.recording_strategy',\n"
            "        'kwargs': {\n"
            "            'signal': '<PRED>',\n"
            "            'topk': 50,\n"
            "            'n_drop': 5,\n"
            "            'rebalance_days': 3,\n"
            "            'only_tradable': True,\n"
            "            'f_is_st_not': 1,\n"
            "            'f_listed_days_min': 120,\n"
            "            'f_pe_ttm_max': 30,\n"
            "        },\n"
            "    }\n"
            "\n"
            "STRATEGY_CONFIG = get_strategy_config()\n"
        ),
    },
    "sandbox_limits": {
        "title": "静态安全门、托管快照声明与 A 股撮合口径",
        "ast_gate": {
            "allowed_modules": sorted(ALLOWED_MODULES),
            "banned_calls": sorted(BANNED_CALLS),
            "forbidden_attrs": sorted(FORBIDDEN_ATTRS),
            "other_rules": [
                "禁止相对 import（如 from .foo import bar）及通配符导入（from x import *）。",
                "禁止 async def 声明任何策略钩子（setup/initialize/generate/generate_batch/on_bar/on_universe/on_tick/on_order_result/on_finish）。",
                "禁止访问私有运行时属性（如 ctx._provider）或越权访问未授权数据。",
            ],
        },
        "snapshot_config": {
            "declaration": "托管模拟盘可通过顶层字面量字典 SDK_CONFIG 声明快照范围（pandas 默认 160-bar）。",
            "allowed_keys": {
                "symbols": "后缀式 A 股列表，最多 100 只",
                "history_bars": "整数 1–250（默认 160）；代码中所有 history(n=...) 的字面量 n 不得大于 history_bars",
                "model_top_n": "整数 0–400（默认 50）",
                "interval_seconds": "整数 10–3600（默认 60）",
                "window_seconds": "整数 10–900（默认 90）",
                "schedule_times": "最多 8 个 HH:MM 字符串，须落在 09:30-11:30 或 13:00-15:00 连续竞价时段内",
            },
            "literal_requirement": "initialize/setup 中的 ctx.universe / ctx.stock_pool / ctx.benchmark 与 history(n) 应使用字面量，便于静态解析快照。",
        },
        "resource_and_trading_defaults": {
            "symbol_format": "SDK 层统一后缀式（600036.SH / 000001.SZ / 430047.BJ）。",
            "price_orbit": "信号/指标数据锁定后复权（daily_backward），撮合成交锁定不复权（daily_unadjusted），禁止未来函数。",
            "ashare_defaults": "佣金 0.0003（最低 5 元）、卖出印花税 0.0005、过户费 0.00001、滑点 5bps、整手 100 股、T+1、回测强制 signal_lag_days=1。",
            "runtime_limits": "源码 <= 256KiB（MCP 保存 <= 200000 字符）；单 tick 输出 <= 4MiB；ctx.state JSON <= 512KiB；单 tick 委托 < 100 笔。",
        },
        "workflow": [
            "1. 先读 qm_guide(topic='backtest', section='pandas_signal'|'pandas_event'|'qlib_config') 与 section='sandbox_limits'。",
            "2. 编写策略源码后先调用 qm_strategy_validate(code=...) 通过协议判定、AST 安全门与依赖检查。",
            "3. 调用 qm_strategy_save 保存草稿取得 strategy_id 与 version。",
            "4. 调用 qm_strategy_verify 异步回测，用 qm_task_status 轮询并用 qm_backtest_report 查报告。",
            "5. 按用户确认调用 qm_strategy_register 登记到个人策略库；启动模拟盘由用户另行调用 qm_sim_runtime。",
        ],
    },
}
