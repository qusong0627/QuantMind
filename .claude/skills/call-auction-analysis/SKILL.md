---
name: call-auction-analysis
description: "A股全市场集合竞价分析（QuantMind TDX 桥数据）——09:26 免费全A竞价快照 + 盘中快照对照：竞价广度/涨跌分布、低开翻红与高开走弱、竞价涨停与封板/炸板、量比（竞价量/昨日全日量）、市值/板块结构、昨日竞价信号兑现与涨停溢价、板块强弱。用户说「集合竞价」「竞价分析」「竞价怎么样」「竞价异动」「低开翻红」「竞价涨停」「竞价量比」时使用。"
---

# call-auction-analysis — 全市场集合竞价分析

把「09:26 竞价定稿快照 → 盘中对照 → 昨日信号兑现」做成一次可复跑的分析。
默认输出 Markdown 报告；`--json` 输出机器可读摘要。

## 快速开始

```bash
# 全量分析 + 盘中对照 + 板块上下文（默认今天）
python3 .claude/skills/call-auction-analysis/scripts/auction_analysis.py --live --sector

# 指定交易日（只做竞价本体 + 昨日兑现）
python3 .claude/skills/call-auction-analysis/scripts/auction_analysis.py --date 20261203

# 机器可读
python3 .../auction_analysis.py --live --json > /tmp/auction.json
```

依赖：`psycopg2`（宿主机可用）；Redis 走裸 RESP（无需 `redis` 包）。
连接参数读项目 `.env`（`DB_*` / `REDIS_*`），DB/Redis 先试 `127.0.0.1` 再试 env 主机名。

## 数据源（唯一事实源）

| 数据 | 位置 | 说明 |
|---|---|---|
| 09:26 全A竞价快照 | PG `tdx_auction_snapshot`（`trade_date, stock_code, last_close, now_price, zaf, volume_hand, fetched_at`） | 免费 `get_pricevol` 一次调用；09:26 档、**09:30 后不补拉**（之后 Volume 变盘中累计） |
| 昨日全日量 / 收盘 | PG `tdx_pricevol_daily`（15:31 档，同构表） | 量比 = 竞价量 ÷ 昨日全日量 |
| 流通市值 / 涨停价 | PG `tdx_more_info_daily`（`ltsz` 亿元、`zt_price`、`dt_price`） | 用前一日数据 |
| 股票名称 | PG `tdx_stock_list_snapshot`（`market_key='5'` 全A） | ST/N/C 前缀靠它判断 |
| 盘中实时 | Redis db3 `market:snapshot:{sh|sz|bj}{code}` Hash（`Now/PreClose/Volume/timestamp`） | 全市场 ~10s 一轮；备选键 `market:snapshot:tdx:{code}` |
| 盘中广度/板块 | Redis db2 `qm:intraday:market:{YYYYMMDD}` Hash `doc`（JSON） | `breadth / sectors / metrics`，60s 刷新 |
| 付费逐笔竞价 | Redis db2 `qm:call_auction:{day}` + `qm:call_auction:status`；归档 `/data/call_auction/date=*/sample-*.json` | `call_auction_watch` 采样 09:15:30/09:20:30/09:25:05/15:00:05；**2026-12-02 起本机 SDK 报 ErrorId=11 Connection failed，Windows 桥同版本可用——已加桥回落（需重启 trade 生效）** |

## 分析口径（必须遵守）

1. **`now_price=0` 不是价格**：09:26 档常见的「无撮合/停牌」占位，`zaf` 一律按 NULL 处理。
   2026-12-03 前的存量行被写过 `zaf=-100%`（假跌幅）——脚本自动按 `now_price>0` 过滤；
   解析器已修（`tdx_ingest/parsers.py::parse_pricevol`，2026-12-03），新数据不会再出现。
2. **涨停价按板别算**：主板 10%、创业板/科创板 20%、北交所 30%；
   名称以 `N`/`C` 开头的新股排除；**ST 实测按 10%**（2026-12-02 的 `zt_price` 校验：
   ST 股 ZTPrice/LastClose ≈ +10%，不是 5%）——脚本默认 `--st-limit 10`。
   涨停判定用 `|竞价价 - 涨停价| <= 0.001`（精确），别用 `zaf>=9.8`（20cm 板会误判）。
3. **竞价量比** = 竞价量(手) ÷ 前一日全日量(手)；统计先过滤竞价量 ≥ `--min-vol`（默认 2000 手），
   否则停牌复牌股会给出 900%+ 的假量比。
4. **盘中对照时点**：快照 10s 一轮，默认取最新；报告里写明对照时刻。
   `market:snapshot` 缺失（停牌/未覆盖）时该股不参与盘中统计。
5. **付费逐笔先判活**：`qm:call_auction:status.failed=true` 或 `errors` 非空 → 分析只用免费快照，
   并在报告里注明「拿不到 09:15–09:25 竞价演化」。

## 报告骨架（按此输出）

1. **数据口径**：覆盖只数、有效只数、无撮合只数、竞价总量/占昨日全日量、对照时点。
2. **竞价广度**：涨/跌/平、中位与均值；有盘中数据时并列「竞价 → 现在」的广度与中位漂移。
3. **信号兑现**：竞价涨幅分档 → 竞价后收益（中位/胜率）；低开翻红 / 高开走弱只数。
4. **竞价涨停**：精确涨停价只数、现仍封/开板、按竞价量排序的名单（名称 + 量 + 状态）。
5. **量能**：量比中位/p75/p90；放量 Top（标注竞价涨幅与现价状态）。
6. **结构**：流通市值分档（涨跌家数、中位、量份额）、板块（主板/创业板/科创/北交/ST）。
7. **昨日兑现**：昨日竞价 → 收盘（中位/胜率，按竞价分档）；昨日涨停股今日竞价溢价/连板。
8. **板块上下文**（`--sector`）：盘中 `doc.sectors` 按 `n>=10` 取强/弱各 5–10 个。
9. **结论与观察点**：只写数据支持的 2–4 条，不做投资建议。

## 常见坑

- 09:26 档错过 09:30 就**不要补拉**：`get_pricevol` 的 Volume 已是盘中累计，口径会污染。
- 盘中 `market:snapshot` 键名是 **市场前缀小写 + 裸码**（`sh600519`），不是后缀式。
- 竞价表 `trade_date` 是字符串 `YYYYMMDD`；别和 `date` 类型混用。
- 北交所/新股（`920xxx`、`N/C` 开头）会污染涨幅榜，统计时单列或排除。
- 昨日涨停自算：用 `tdx_pricevol_daily` 的 `now_price` 对前一日 `last_close` 按板别算，
  不要依赖 `tdx_zdt_daily`（该表当前为空）。
- Windows 桥的 aidata 批量接口参数是 SDK 原生 kwarg **`stock_list/field_list/type`**，
  不是平台 worker 的 `symbols`（传错会 `TypeError`）；桥返回 `{symbol: {Time/Price/Volume/LeaveQty}}`。
- 本机 SDK 与桥回落都失败时，`call_auction_watch` 会按档期重试并在 `status.errors` 留证据；
  `qm:call_auction:{day}` 无行 ≠ 没跑，先看 `qm:call_auction:status` 的 `sample/failed`。
- 大盘/板块级数据在 `--sector` 段用的是**盘中** 397 个 TDX 板块，不是竞价时点数据；
  报告里要写清「09:3x 板块强弱」而不是「竞价板块强弱」。

## 维护

- 表结构或键名变更时，只改 `scripts/auction_analysis.py` 顶部的 `SQL_*` 常量与 `SNAPSHOT_KEY_*`。
- 若未来恢复付费逐笔：`qm:call_auction:{day}` Hash 的 field=前缀码，value=每票摘要 JSON
  （`rows` 为逐笔虚拟撮合序列），可直接并入「竞价演化」章节。
