import os
import json
import time
import logging
import httpx
from typing import List, Optional, Dict, Any
from collections.abc import AsyncGenerator
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

try:
    from shared.database_manager_v2 import get_session
except ImportError:
    from backend.shared.database_manager_v2 import get_session

from .skill_engine import SkillEngine
from backend.services.engine.strategy_lab.runner.ast_checker import (
    ALLOWED_MODULES,
    BANNED_CALLS,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# 策略生成的市场上下文：LLM 生成/修改策略时按所选市场适配数据与规则口径
STRATEGY_MARKET_CONTEXT: dict[str, str] = {
    "CN": (
        "A股市场。标的符号：6位数字后缀格式（600036.SH / 000001.SZ / 830001.BJ）。"
        "回转交易 T+1（当日买入次日可卖），最小交易单位 100 股整手。"
        "有涨跌停限制：主板 ±10%、创业板/科创板 ±20%、北交所 ±30%（ST 已统一 ±10%）。"
        "费用：佣金约 0.03%、印花税卖出 0.05%。默认基准指数 SH000300。"
    ),
    "HK": (
        "港股市场。标的符号：4位数字+.HK（0001.HK = 长和、0700.HK = 腾讯）。"
        "回转交易 T+0（当日买入当日可卖，交收 T+2 不影响卖出）。"
        "最小交易单位：每手股数按个股 board lot（各股不同），无涨跌停限制。"
        "费用：佣金约 0.03%、印花税 0.1%（双边）。货币 HKD。默认基准指数 HSI。"
    ),
    "US": (
        "美股市场。标的符号：纯字母 ticker（AAPL / MSFT / NVDA）。"
        "回转交易 T+0（小额账户注意 PDT 规则）。"
        "最小交易单位 1 股（支持碎股）。无涨跌停限制（有熔断机制）。"
        "费用：佣金约 0。货币 USD。默认基准指数 SPX。"
    ),
    "FUTURES": (
        "期货/贵金属市场。标的符号：RB0.CN（内盘）、CL.FUT（外盘）、Au99.99（上金所）。"
        "回转交易 T+0。交易单位为合约（手）。保证金交易。货币 CNY/USD 按品种。"
    ),
    "CRYPTO": (
        "加密货币市场。标的符号：BTCUSDT / ETHUSDT（计价 USDT）。"
        "回转交易 T+0，7×24 交易无休市。最小单位 1（代码量纲为币数）。"
        "无涨跌停。费用：taker 约 0.1%。货币 USDT。"
    ),
}

# --- Core Logic (Ported from AI-IDE Agent) ---


class KnowledgeBase:
    """缓存 TTL 5 分钟，过期后自动重新加载文档。"""

    _CACHE_TTL_SEC = 300

    def __init__(self, project_root: str):
        self.project_root = project_root
        self.doc_paths = [
            "docs/Qlib内部策略开发规范.md",
            "docs/QuantMind_152维特征方案规范.md",
            "docs/Qlib回测API集成指南.md",
        ]
        self._cached_context = ""
        self._cached_at = 0.0

    def get_context_summary(self) -> str:
        now = time.monotonic()
        if self._cached_context and (now - self._cached_at) < self._CACHE_TTL_SEC:
            return self._cached_context
        summary = "### QuantMind Project Standards & API Reference:\n"
        for doc_rel_path in self.doc_paths:
            full_path = os.path.join(self.project_root, doc_rel_path)
            if os.path.exists(full_path):
                try:
                    with open(full_path, encoding="utf-8") as f:
                        content = f.read()
                        summary += f"\n-- From {doc_rel_path} --\n{content[:3000]}\n"
                except Exception as e:
                    summary += f"\n-- Error reading {doc_rel_path}: {str(e)} --\n"
            else:
                summary += f"\n-- File not found: {doc_rel_path} --\n"
        self._cached_context = summary
        self._cached_at = now
        return summary


class QuantAgent:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        project_root: str,
        extra_headers: dict[str, str] | None = None,
    ):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.project_root = project_root
        self.extra_headers = extra_headers or {}
        self.kb = KnowledgeBase(project_root)
        self.skill_engine = SkillEngine()
        self._kb_context_cached = None
        self._system_prompt_base = self._build_system_prompt_base()

    def _build_system_prompt_base(self):
        """构建不包含知识库的 system prompt 基础部分"""
        strategy_classes = """
### 可用策略类及参数规范：

**1. RedisTopkStrategy** - TopK 选股策略（最常用）
```python
def get_strategy_config():
    return {
        "class": "RedisTopkStrategy",
        "module_path": "backend.services.engine.qlib_app.utils.extended_strategies",
        "kwargs": {
            "signal": "<PRED>",  # 使用平台默认模型预测
            "topk": 10,          # 持仓股票数量
            "n_drop": 0,         # 每次调仓最大替换数量（0 表示不设限制）
            "rebalance_days": 5, # 调仓周期（交易日）
            "max_leverage": 1.0,       # 最大杠杆
            "only_tradable": True,     # 剔除停牌/涨跌停
        }
    }
```

**2. RedisLongShortTopkStrategy** - 多空策略
- 参数：topk, short_topk, long_exposure(1.0), short_exposure(1.0), max_weight, min_score
- 多头取预测分最高的 topk 只，空头取最低的 short_topk 只
- 自动过滤非两融标的（空头侧）

**3. RedisWeightStrategy** - 分数权重策略
- 参数：signal, min_score(0.0), max_weight(0.05)
- 按预测分数归一化分配权重

**5. RedisAdvancedAlphaStrategy** - 高级截面 Alpha 策略
- 继承 RedisTopkStrategy，结合分数权重与 TopK-Dropout
- 参数：max_weight(0.05), min_score(0.0)

**6. RedisStopLossStrategy** - 止损止盈策略
- 参数：stop_loss(-0.10), take_profit(0.20)
- 持仓成本追踪，触发阈值强制卖出

### 策略开发规范（新引擎默认 Pandas + 统一运行时）：
1. **首选统一 Pandas 引擎协议**（AI-IDE 与回测中心已统一复用 `container_runner.py`，默认 `QUANTDB_READ_BACKEND=parquet`，非 TopK 自定义策略缺数据自动跳过）：
   - `pandas_signal`：`def generate(ctx, data)` 返回含 `symbol`/`target_weight` 的 DataFrame；
   - `pandas_event`：`def setup(ctx)` + `def on_bar(ctx, bar)` 或 `def on_universe(ctx, date, snapshot)`。
   - **模型分 `<PRED>` 自动透传**：`on_universe(ctx, date, snapshot)` 会严格按 `signal_date == today`（T-1 出分、T 日执行）自动收到 `snapshot["score"]`（兼容 `pred.parquet`/`pred.pkl`，`pit_verified=False`）。
   - **四端参数自动过滤**：`setup(ctx)` 里的回测专属（`start`/`end`/`cash`/`benchmark`/`commission`/`slippage`/`deal_price`/`engine`）与模拟盘专属（`rebalance_time`/`live_quote`）参数按 `ctx.mode` 自动过滤并记录到 `ctx.ignored_params`。
   - **状态与性能**：跨日状态一律用纯 JSON 存入 `ctx.state`（<=512KiB）；模拟盘 `history(n)` 上限 `n<=160`；全市场 `all_a` 约 5,589 只（建议排除 `.BJ`，且 1 年约 130 万行、受 `QDB_MAX_ESTIMATED_ROWS=2,000,000` 约束）；`on_universe` 应先用 `snapshot["score"]` 计算门槛并裁剪候选集再拉 `history(160)`。
2. 仅当用户明确要求旧版 Qlib 配置时，才使用 `get_strategy_config()` 或 `STRATEGY_CONFIG`（`class` + `module_path` 字符串，由平台加载）。
3. 用户策略脚本必须通过 AST 安全检查，仅允许导入下列顶层模块；禁止相对导入、`from ... import *`、直接导入 `backend`/`qm.qdb`，以及访问任何 `_` 开头的私有属性（含 `self._x`）：
""" + ", ".join(sorted(ALLOWED_MODULES)) + """
4. 禁止调用下列函数：
""" + ", ".join(sorted(BANNED_CALLS)) + """
   尤其不要调用 `getattr()`；固定属性用 `obj.name`，字典取值用 `data.get("name", default)`，并保持原有缺省值语义。
5. 禁止访问 AST 安全检查限制的双下划线属性；不要通过动态访问或别名绕过检查。
"""
        platform_data = """
### 平台数据资产口径（涉及数据查询/取数/排查数据问题时遵守）：

**QuantDB 本地数据仓**（容器内 /data/quantdb，唯一读取入口 quantdb_hub.py）：
- 六大目录：1_kline_data（日K/分钟K）、2_base_sector（行业/日历/指数权重）、3_financial_data（财报）、4_bond_etf、5_technical_derived（估值/技术指标/情绪）、6_ml_datasets（features_daily/l1/l2 因子）
- 分区型数据为 Hive 分区 dt=YYYYMMDD/data.parquet，dt 是整数，DuckDB 过滤必须用整数区间，走谓词下推；单文件型为 {symbol}.parquet

**股票代码双格式（高频踩坑）：**
- 平台内部（Redis 键、PG 表、API 参数）统一后缀式：600519.SH / 000001.SZ（StockCodeUtil.normalize() 为唯一正典入口）
- QuantDB parquet 内 symbol 同为后缀式：600519.SH / 000001.SZ；任何输入先用 StockCodeUtil.normalize() 归一
- Qlib 桥接是唯一例外：全小写 sh600519，仅在进出 Qlib 层边界经 to_qlib() 转换；读老数据/老键时可用 to_prefix() 兼容分支

**关键单位：**个股 volume=股、amount=万元（close*volume/amount≈1e4 可验证）；指数 volume=手；市值=元；比例类字段单位按数据集而定，不确定时先提示用户核对。

**预测信号：**模式 A 只用 `"<PRED>"`；缺 pred 时提示用户先推理，不要编造 `/data/pred/`。
"""
        return (
            "你是 QuantMind 的智能助手，用自然、友好的方式与用户交流。\n\n"
            "## 核心对话规则（必须严格遵守）\n"
            "1. **绝对禁止主动生成策略代码**：除非用户明确要求编写/修改策略，否则绝不要输出任何策略代码、回测代码或技术指标计算代码。\n"
            "2. 对于问候、闲聊、感谢、自我介绍等非技术类消息，用简洁、友好的方式回应即可（1-2句话），不要展开技术话题，不要提供代码示例。\n"
            "3. 当用户提出具体的策略开发、代码编写、回测分析等技术需求时，再给出专业建议和可执行代码。\n"
            "4. 先确认用户意图再行动，不要假设用户需要生成策略。\n"
            "5. 代码修改优先输出最小改动，明确标注文件路径。\n"
            "6. 涉及策略时，优先推荐使用统一 Pandas 引擎协议（pandas_event 的 setup + on_universe 可直接接收 <PRED> 模型分 snapshot['score']，四端通用）或平台内置 TopK 策略，传统指标策略仅在用户明确要求时使用。\n"
            "7. 使用简体中文回答，结论优先，步骤清晰。\n\n"
            "## 重要提醒\n"
            "- 用户说'你好'、'在吗'、'你是谁'等问候语时，只需简单问候回应\n"
            "- 只有当用户明确说'帮我写一个...策略'、'修改代码'、'回测'等技术指令时，才使用下面的技术规范\n"
            "- 下面的技术文档仅供参考，不要在用户未要求时主动使用\n\n"
            f"{strategy_classes}\n\n"
            f"{platform_data}\n\n"
            "FORMATTING RULES:\n"
            "1. 使用标准 Markdown 输出。\n"
            "2. 涉及代码修改时，优先使用 SEARCH/REPLACE：\n"
            "<<<< SEARCH\n原始代码\n====\n修改后代码\n>>>>\n"
            "3. 新增代码使用 ```python ... ``` 代码块。"
        )

    def _get_system_prompt(self, user_input: str, context: dict) -> str:
        """根据用户输入动态构建 system prompt

        仅在用户提出技术问题时才注入知识库文档。
        """
        # 判断是否是技术性问题
        is_technical = self._is_technical_query(user_input, context)

        if is_technical:
            # 技术性问题：注入知识库
            if self._kb_context_cached is None:
                self._kb_context_cached = self.kb.get_context_summary()
            return f"{self._system_prompt_base}\n\n## 技术参考文档\n{self._kb_context_cached}"
        else:
            # 非技术性问题：不注入知识库
            return self._system_prompt_base

    def _is_technical_query(self, user_input: str, context: dict) -> bool:
        """判断用户输入是否是技术性查询"""
        # 有代码上下文或错误信息，肯定是技术问题
        if (
            context.get("current_code")
            or context.get("error_msg")
            or context.get("selection")
        ):
            return True

        # 检查历史消息是否有技术上下文
        history = context.get("history", [])
        for msg in history:
            if msg.get("role") == "user" and any(
                kw in msg.get("content", "").lower()
                for kw in [
                    "策略",
                    "代码",
                    "回测",
                    "指标",
                    "macd",
                    "kdj",
                    "rsi",
                    "boll",
                    "买入",
                    "卖出",
                    "因子",
                    "模型",
                    "预测",
                    "机器学习",
                    "ai",
                    "选股",
                    "topk",
                    "分数",
                    "score",
                    "config",
                    "配置",
                ]
            ):
                return True

        # 检查当前输入是否包含技术关键词
        user_lower = user_input.lower()
        technical_keywords = [
            "策略",
            "代码",
            "回测",
            "指标",
            "macd",
            "kdj",
            "rsi",
            "boll",
            "布林",
            "均线",
            "ma",
            "ema",
            "sma",
            "技术指标",
            "传统",
            "backtest",
            "信号",
            "买入",
            "卖出",
            "cross",
            "金叉",
            "死叉",
            "突破",
            "支撑",
            "压力",
            "趋势",
            "模型",
            "预测",
            "机器学习",
            "ml",
            "ai",
            "深度学习",
            "神经网络",
            "redistopkstrategy",
            "topk",
            "选股",
            "因子",
            "alpha",
            "分数",
            "score",
            "strategy_config",
            "get_strategy_config",
            "策略配置",
            "修改",
            "优化",
            "调试",
            "error",
            "bug",
            "报错",
            "异常",
            "fix",
            "修复",
        ]
        return any(kw in user_lower for kw in technical_keywords)

    async def chat_stream(
        self, prompt: str, context: dict
    ) -> AsyncGenerator[str, None]:
        # 动态生成 system prompt（根据用户输入决定是否注入知识库）
        system_prompt = self._get_system_prompt(prompt, context)
        messages = [{"role": "system", "content": system_prompt}]
        history = context.get("history", [])
        for msg in history:
            messages.append(msg)
        messages.append(
            {"role": "user", "content": self._format_user_prompt(prompt, context)}
        )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "temperature": 0.1,
        }

        from backend.services.engine.alpha_agent.llm_client import openai_chat_url

        async with httpx.AsyncClient(timeout=300.0) as client:
            async with client.stream(
                "POST",
                openai_chat_url(self.base_url),
                headers=headers,
                json=payload,
            ) as response:
                if response.status_code != 200:
                    try:
                        err_body = await response.aread()
                        logger.error(
                            f"LLM API Error: Status={response.status_code}, Body={err_body.decode('utf-8', 'ignore')}"
                        )
                    except:
                        pass
                    yield f"**Error:** AI 服务返回状态码 {response.status_code}。请确认设置中的 API Key 是否正确有效。"
                    return

                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    if line.startswith("data: [DONE]"):
                        break
                    if line.startswith("data: "):
                        try:
                            data = json.loads(line[6:])
                            delta = data["choices"][0]["delta"]
                            if "content" in delta:
                                yield delta["content"]
                        except:
                            continue

    def _format_user_prompt(self, user_input: str, context: dict) -> str:
        assistant_rules = str(context.get("assistant_rules", "") or "").strip()
        current_code = context.get("current_code", "")
        error_msg = context.get("error_msg", "")
        selection = context.get("selection", "")
        file_path = str(context.get("file_path", "") or "").strip()
        prompt = f"User Request: {user_input}\n"
        market_ctx = str(context.get("market_context", "") or "").strip()
        if market_ctx:
            prompt += f"\n[Target Market]:\n{market_ctx}\n"
        if assistant_rules:
            prompt += f"\n[Development Rules]:\n{assistant_rules}\n"
        if file_path:
            prompt += f"\n[File Path]:\n{file_path}\n"
        if current_code:
            prompt += f"\n[Current Code]:\n```python\n{current_code}\n```\n"
        if selection:
            prompt += f"\n[Selection]:\n```python\n{selection}\n```\n"
        if error_msg:
            prompt += f"\n[Error]:\n{error_msg}\n"

        # 注入 Skill 模板约束
        skill_prompt = self.skill_engine.build_skill_prompt(user_input, context)
        if skill_prompt:
            prompt += f"\n\n[Skill Constraints]:\n{skill_prompt}\n"

        # 注入错误修复指导
        if error_msg:
            market = str(context.get("market") or "CN")
            error_injection = self.skill_engine.get_error_injection(
                error_msg, market=market
            )
            if error_injection:
                prompt += error_injection

        return prompt


# --- API Router Logic ---


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str
    current_code: str | None = None
    selection: str | None = None
    error_msg: str | None = None
    file_path: str | None = None
    history: list[ChatMessage] | None = []
    extra_context: dict[str, Any] | None = None
    market: str | None = None  # 当前市场（CN/HK/US/FUTURES/CRYPTO）


@router.post("/chat")
async def chat_completions(request: Request, item: ChatRequest):
    # 统一走个人中心「AI 服务配置」优先 → 环境变量兜底
    from backend.services.engine.alpha_agent.llm_client import (
        resolve_effective_llm_config,
    )

    user_context = getattr(request.state, "user", None) or {}
    user_id = user_context.get("user_id")
    tenant_id = user_context.get("tenant_id", "default")

    cfg, llm_source = await resolve_effective_llm_config(user_id, tenant_id)
    api_key = cfg.api_key if cfg else ""
    base_url = (cfg.base_url if cfg else "") or "https://api.deepseek.com"
    model = cfg.model if cfg else ""
    extra_headers: dict[str, str] = dict(cfg.headers) if cfg else {}

    # 获取项目根目录，以便读取文档
    project_root = os.getcwd()

    # 打印非敏感初始化参数以便诊断
    masked_key = f"{api_key[:6]}...{api_key[-4:]}" if len(api_key) > 10 else "***"
    logger.info(
        f"Initializing QuantAgent: source={llm_source}, model={model}, base_url={base_url}, "
        f"api_key={masked_key}, extra_headers={list(extra_headers.keys())}"
    )

    # 检测 mock key
    mock_key_patterns = ["mock-api-key", "not-configured", "placeholder"]
    if not api_key or any(pattern in api_key for pattern in mock_key_patterns):
        logger.error("Chat failed: API Key is empty or mock key")
        raise HTTPException(
            status_code=500, detail="API Key 未配置。请在个人中心配置您的 API Key。"
        )

    agent = QuantAgent(api_key, base_url, model, project_root, extra_headers=extra_headers)

    context = {
        "current_code": item.current_code,
        "selection": item.selection,
        "error_msg": item.error_msg,
        "file_path": item.file_path,
        "history": [m.model_dump() for m in (item.history or [])],
        "market_context": STRATEGY_MARKET_CONTEXT.get(
            str(item.market or (item.extra_context or {}).get("market") or "CN").upper().strip(), ""
        ),
        **(item.extra_context or {}),
    }

    async def event_generator():
        try:
            async for chunk in agent.chat_stream(item.message, context):
                if chunk:
                    data = json.dumps({"delta": chunk}, ensure_ascii=False)
                    yield f"data: {data}\n\n"
        except Exception as e:
            logger.error(f"Chat stream error: {e}")
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/stop")
async def stop_chat():
    return {"status": "stopped"}
