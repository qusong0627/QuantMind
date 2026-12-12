# QuantMind 2.0 功能指南（完整版）

> 本文档面向 LLM / 开发者，系统描述 QuantMind 2.0 版本的完整功能结构与实现要点，便于快速理解本项目的模块边界、数据流与关键接口。

---

## 0. 文档使用说明（阅读前必读）

- **项目定位**：QuantMind（量化大脑）是面向个人量化研究者、投研团队与机构的一体化 **AI 原生量化交易平台**，开源版（OSS）采用单容器部署。
- **技术栈**：后端 Python FastAPI（微服务单入口 `backend/main_oss.py`），前端 Electron + React + TypeScript。
- **核心能力闭环**：
  ```text
  数据底座 -> 因子挖掘 -> 模型训练 -> 批量推理 -> 组合回测 -> 模拟交易 -> 生产监控
  ```
- **股票代码规范（CRITICAL）**：全系统（后端 / 前端 / PostgreSQL / Redis / API / 行情）统一使用**后缀格式**（如 `600036.SH`、`000300.SH`）。后端统一走 `backend/shared/stock_utils.py -> StockCodeUtil.normalize()` / `to_suffix()`（`to_prefix()` 仅作过渡兼容读取老数据，新写入禁用）；前端统一走 `electron/src/utils/portfolioUtils.ts -> normalizeSymbol()`（`normalizeStockCode()` 已废弃）。唯一例外是进出 Qlib 层边界时经 `StockCodeUtil.to_qlib()` 转为全小写 `sh600036`（不落库）。
- **Redis 库分配**：0=general、1=auth、2=trade、3=market、4=backtest、5=cache。

---

## 1. 版本总览

QuantMind 2.0 围绕五大方向升级：

| # | 方向 | 一句话说明 |
| --- | --- | --- |
| 1 | 分析类工具 | 新增市场分析与投研分析工具矩阵，全面分析资金走向与未来趋势 |
| 2 | 模型工场 | 模型支持增至 **13 种**，覆盖树模型/线性/DL 全类型 |
| 3 | 数据同步 | QuantDB 在线增量同步 + 前端同步调度，数据获取更便捷 |
| 4 | 一键部署 | 后端打包完整镜像，`full-deploy.sh` / `update.sh` / `make-offline-pkg.sh` 一键部署与离线分发 |
| 5 | 模型广场 | 新增 Model Hub，支持模型免费共享与下载 |

---

## 2. 功能一：分析类工具（资金走向 + 未来趋势）

### 2.1 市场分析平台（Market Analysis）

**前端页面**：`electron/src/features/market-analysis/pages/MarketAnalysisPage.tsx`
**后端模块**：`backend/services/api/market_analysis/`
**API 前缀**：`/api/v1/market-analysis`（见 `backend/services/api/market_analysis/router.py`）

包含以下可视化与分析能力：

| 子能力 | 说明 | 关键组件/接口 |
| --- | --- | --- |
| 大盘全景看板 | 核心指数快照、涨跌家数、涨停/跌停、赚钱效应、市场情绪温度计 | `MarketBreadthCard`；`GET /breadth`、`GET /indices/overview` |
| 多周期资金流向 | 1/3/5/10/20 日可切换，板块与个股主力资金净流入/净流出排行 | `CapitalFlowHorizontalBarChart`；`GET /money-flow/stocks` 等 |
| 资金流动全景图 | 主力 vs 散户资金流动桑基图（Sankey），呈现资金传导链条 | `CapitalFlowSankeyChart` |
| 行业热力矩形图谱 | 申万一级行业 Treemap 热力图，捕捉行业强度与轮动 | `ShenwanHeatmapChart`；`GET /heatmap` |
| 个股资金流拆解 | 超大单/大单/中单/小单明细 + 主力净占比 | `StockMoneyFlowTable` |
| 概念/行业标签查询 | 双向查询面板，快速定位主题机会 | `TagLookupPanel` |

**资金流数据模型**（`backend/services/api/market_analysis/money_flow.py`）：板块/个股维度主力资金流入/流出/净流向记录，存储于 `qm_sector_daily_metrics.details` JSON 字段（`money_flow` 键），支持桑基图所需结构，不新增数据表。

### 2.2 投研聚合平台（Research Platform）

**前端页面**：`electron/src/pages/ResearchPlatformPage.tsx`
**服务层**：`electron/src/services/researchService.ts`（`/api/v1/research/overview`）

- 全市场截面扫描与多因子组合筛选，覆盖维度：
  - **资金流向**（主力净流入区间过滤）
  - **风格因子**（β20、特质波动、价值、规模、市值排名）
  - **行业因子**（行业强度、相对动量、拥挤度、行业轮动速度）
  - **筹码因子**（获利盘 20/60/120、成本 90 宽）
  - **技术/量价因子**（ATR、KDJ、MACD、量比、OBV 等）
- 输出用于研判未来趋势的候选标的池。

### 2.3 高级分析服务

- `electron/src/services/advancedAnalysisService.ts`：高级分析接口封装，含直方图边界保留等数据修复（避免图表丢失 bin 边界）。

---

## 3. 功能二：13 种模型工场

### 3.1 模型清单

| 类别 | 模型 | 定位 |
| --- | --- | --- |
| 树模型 | LightGBM | 首选基线，IC 最稳定，3 分钟出基准 |
| 树模型 | XGBoost | 与 LGB 异构，Stacking 互补 |
| 树模型 | CatBoost | 原生支持类别特征，行业特征场景优势最大 |
| 树模型 | RandomForest | Bagging 对照基线，判断非线性价值 |
| 线性 | Ridge | 线性 sanity check，必跑诊断基线 |
| DL | GRU | DL 性价比最高，入门首选 |
| DL | LSTM | 长程记忆，实测提升有限 |
| DL | ALSTM | 注意力 LSTM，捕捉事件驱动行情 |
| DL | Transformer | 自注意力全局长程依赖，需大数据量 |
| DL | TabNet | 表格专用 DL，自带特征选择，吃扁平特征 |
| DL | TCN | 因果卷积，训练快 ~50%，捕捉波动率突变 |
| DL | NativeTFT | 轻量化 TFT（GRU 编码+注意力+门控残差） |
| DL | MLP | 神经网络基线，判断时序建模是否值得 |

### 3.2 模型训练流程能力

- **可视化训练配置**：`electron/src/pages/training/`（训练参数、特征选择、WFA 稳定性诊断）。
- **WFA 滚动窗口稳定性诊断**：rolling / expanding 多窗分别回测，输出各窗 IC 与「稳定 / 不稳定」结论；仅支持 LightGBM / XGBoost / CatBoost / Ridge（`docker/training/diagnostics/wfa.py`）。
- **Stacking 多模型集成**：时序 K-Fold OOF + Ridge 元学习器（`docker/training/train.py: train_stacking`）；推理侧 `backend/services/engine/inference/model_loader.py` 支持 `is_ensemble` + `stacking`。**当前无 GUI 多选入口**，需导入训练配置文件（`model_types` ≥ 2 且 `ensemble_method: stacking`）。
- **参数优化实验室**：支持 Top-K 策略参数（`topk` / `n_drop` 等）的**网格搜索**（`GridSearchPanel.tsx`）与**遗传算法优化**（`GeneticOptimizationPanel.tsx`）（位于 `electron/src/components/optimization/`）。
- **Optuna 超参搜索（后端可选 · 暂无前端入口）**：`docker/training/train.py: _tune_tree_hyperparams` 以验证集 Rank ICIR 为目标做 TPE 搜索，仅树模型；需 payload 顶层显式传 `optuna.enabled=true`，未安装 optuna 时自动降级跳过。
- **算力调度**：本地 Docker 训练（CPU；`local_docker_orchestrator.py` 自动探测并挂载 GPU）；远程**自建 GPU 节点（AutoDL）**（`remote_ssh_orchestrator.py`、`node_manager.py`），需先在个人中心/后台配置节点。
- **模型注册中心**：`backend/shared/model_registry.py`（`model_registry_service`），统一模型元数据、默认模型、策略绑定、启停/归档、集成模型注册。
- **推理引擎**：`backend/services/engine/inference/`（`model_loader.py` 支持 LightGBM/XGBoost/CatBoost/sklearn/PyTorch 多框架加载）。
- **训练/推理 API**：`backend/services/api/routers/model_training.py`（训练任务、模型 CRUD、默认模型、策略绑定、集成模型）。

---

## 4. 功能三：数据同步与自动更新

### 4.1 QuantDB 在线增量同步

**脚本**：`backend/scripts/quantdb_daily_sync.py`（A 股唯一数据同步入口）

- **数据流**：
  ```text
  QuantDB SDK sync_dataset() -> data/quantdb/ (parquet 增量更新)
  -> 批量填充 PG stock_daily_latest (DuckDB join + execute_values)
  -> 增量更新 Qlib 缓存 (data/quantdb/.qlib_cache/cn_data)
  ```
- **覆盖数据集**：日线（未复权/前复权/后复权）、指数日线、融资融券、估值、技术指标、市场情绪、ML 特征/L1/L1+L2 因子、因子字典、ETF K 线与因子等。
- **常用命令**：
  ```bash
  python backend/scripts/quantdb_daily_sync.py                                  # 每日增量同步
  python backend/scripts/quantdb_daily_sync.py --full                           # 全量重灌（自 2016-01-04 起）
  python backend/scripts/quantdb_daily_sync.py --parquet-only                   # 仅同步 parquet（不更新 PG/Qlib）
  python backend/scripts/quantdb_daily_sync.py --datasets daily_forward,valuation  # 指定数据集
  python backend/scripts/quantdb_daily_sync.py --status                         # 查看同步状态
  ```

### 4.2 前端同步调度与多市场 Hub

- **绑定入口**：登录系统后在【个人中心】➔【数据平台】填入 QuantDB API Key 一键绑定并触发在线同步。
- **定时同步调度**：系统不内置默认市场数据同步调度；是否开启与触发时间一律以用户在前端「同步调度」保存的 Redis 配置（`quantmind:sync_schedule:{market}`）为准，未配置时各市场默认 `enabled=false`。
- **市场 Hub 适配**：`backend/services/engine/data_platform/` 按市场注册数据 Hub（CN/HK/US/CRYPTO/FUTURES），K 线与行情查询统一经 `quantdb_hub.py -> QuantDBDataHub` 等适配器访问。

---

## 5. 功能四：完整镜像与一键部署

**部署脚本**：`deploy/`（说明见 `deploy/README.md`）

| 方式 | 脚本 | 场景 |
| --- | --- | --- |
| 完整部署 | `deploy/full-deploy.sh` | 从 CDN 或离线包拉取完整镜像、业务数据、模型与 Qlib 数据，开箱即用 |
| 一键更新 | `deploy/update.sh` | 已部署服务器更新代码、核心服务及 QwenPaw 技能 |
| 离线包制作 | `deploy/make-offline-pkg.sh` | 打包完整离线分发包，供无外网或内网环境部署 |

**完整部署**（一条命令）：
```bash
curl -fsSL https://gitee.com/qusong0627/QuantMind/raw/master/deploy/full-deploy.sh | sudo bash
```
离线包内置：预构建镜像（`images.tar.zst`）、业务数据（`data-system.tar.zst`）、PostgreSQL 初始化备份（`postgres-all.sql.zst`）、QwenPaw 模型卷。

**部署完成后访问**：
- 桌面客户端（Electron）连接 `http://<IP>:8000`
- API 网关 `http://<IP>:8000`、Swagger 文档 `http://<IP>:8000/docs`
- 默认管理员 `admin` / `admin123`

**一键更新**：`sudo bash deploy/update.sh`（保留 PostgreSQL、Redis、`data/`、`models/`、`db/qlib_data/`，不丢失数据库与模型资产）。

**服务端口**：api `8000` / engine `8001` / trade `8002` / stream `8003` / data gateway `8004` / mcp `8010` / qwenpaw `8088`。

---

## 6. 功能五：模型广场（Model Hub）

### 6.1 定位

模型广场（Model Hub）是 **QuantDB 开放生态**的共享能力，前端提供完整的浏览、发布、下载与导入体验。

**前端页面**：`electron/src/pages/ModelHubPage.tsx`
**服务层**：`electron/src/services/modelHubService.ts`
**API 与回退策略**：
- 列表/详情查询**优先直连远程 QuantDB 网关**（默认 `https://quantdb.quantmind.cloud`，支持 `localStorage.quantdb_api_host` 或 `VITE_QUANTDB_API_HOST` 覆盖）；列表查询失败时自动回退至本地网关 `${API_GATEWAY}/api/v1/hub/models`。
- 写操作（上传凭证、发布、导入、点赞、下架）统一经本地网关代理转发，由后端注入服务端 `QUANTDB_API_KEY`，前端不携带明文密钥。

### 6.2 核心能力

| 能力 | 说明 |
| --- | --- |
| 浏览与检索 | 按市场、算法、关键词、作者、排序（默认按 Sharpe）多维度筛选，分页浏览 |
| 一键下载导入 | 广场发现模型 → 下载模型包 → 一键导入本地验证（`ModelHubCard` 下载按钮） |
| 一键发布共享 | 选择本地已训练模型 → 上传模型文件 → 发布；模型元数据与回测指标同步至广场（`PublishModelModal`） |
| 可见性控制 | `public`（公开全社区可见）/ `unlisted`（凭分享码可见） |
| 社交互动 | 模型点赞 |
| 详情抽屉 | 模型详情、回测指标、导入操作（`ModelHubDetailDrawer`） |

### 6.3 发布流程（前端链路）

1. 选择本地模型（`listUserModels`）→ 2. 获取上传 ticket（`upload_url`）→ 3. 直传模型包 → 4. 调用 `publishModel` 激活发布 → 5. 广场可见。
- 入口：模型管理页（`electron/src/pages/ModelRegistryPage.tsx`）「发布到广场」按钮，或广场页「发布我的模型」。

### 6.4 后期规划

模型广场将持续完善，逐步开放模型**免费共享、下载与评价体系**，让优质策略模型在社区流动。

---

## 7. 已落地的扩展核心模块

### 7.1 远程 MCP 服务（端口 8010）

- **定位**：基于 Streamable HTTP + JSON-RPC 2.0 的远程工具适配层（`backend/services/mcp/`），作为 `backend/main_oss.py` 第 5 服务进程运行，业务真源仍在 API（8000）与 Engine（8001）。
- **鉴权与能力**：复用 AK/SK（`quant.read` / `task.run` scope），提供模型训练、推理、因子挖掘、策略回测与统一任务管理共 20 个核心工具，供 Claude Desktop、Cursor 等外部 Agent 调用。
- **前端配置**：【个人中心】➔【MCP 配置】（`electron/src/features/user-center/components/McpSettings.tsx`）动态推导连接地址并管理 MCP Key。详见 `docs/MCP_OSS_第一阶段设计.md`。

### 7.2 QuantBot / QwenPaw（端口 8088）

- **定位**：量化 AI 助手独立容器（`docker/Dockerfile.qwenpaw`，对外端口 `8088`），与 `quantmind` 共享代码挂载与 `/data` 存储卷，内置 `reportlab` 与中文字体，可直接将 Markdown 研报转换为 PDF。
- **技能与人格管理**：统一入口为 `scripts/quantbot_init.sh`（经 API 导入 `skills/` 技能池、启用并写入量化人格）；部署与升级链路统一通过 `deploy/sync-qwenpaw-skills.sh` 经 `docker exec qwenpaw` 同步。

### 7.3 技能中心报告归档（`/api/v1/reports`）

- **后端入口**：`backend/services/engine/routers/report_archive.py`（前缀 `/api/v1/reports`，经 `engine_proxy.py` 转发至 engine `8001`），是报告浏览、上传、移动与删除的唯一入口。
- **存储约定**：归档根目录为 `QM_REPORT_ARCHIVE_DIR`（默认 `/data/reports/stock_reports`），目录结构 `{根}/{市场中文名}/{股票名}/{股票名}{代码}_{日期}_{报告类型}.{md,pdf}`，统一承接 QuantBot 各投研技能落盘的报告并在前端「技能中心 → 股票报告」展示。

---

## 8. 相关模块索引（快速定位）

| 功能 | 后端 | 前端 |
| --- | --- | --- |
| 市场分析 | `backend/services/api/market_analysis/` | `electron/src/features/market-analysis/` |
| 投研聚合 | `backend/services/api/routers/research_service.py`、`research_features_service.py` | `electron/src/pages/ResearchPlatformPage.tsx` |
| 模型训练/推理 | `backend/services/api/routers/model_training.py`、`backend/services/engine/inference/` | `electron/src/pages/training/`、`electron/src/pages/ModelRegistryPage.tsx` |
| 模型注册中心 | `backend/shared/model_registry.py` | — |
| 参数优化实验室 | `backend/services/engine/qlib_app/` | `electron/src/components/optimization/` |
| 数据同步与调度 | `backend/scripts/quantdb_daily_sync.py`、`backend/services/engine/data_platform/` | 【个人中心】➔【数据平台】 / 同步调度 |
| 一键部署 | `deploy/full-deploy.sh`、`deploy/update.sh`、`deploy/make-offline-pkg.sh` | — |
| 模型广场 | 本地网关代理 `/api/v1/hub/models` | `electron/src/pages/ModelHubPage.tsx` |
| 远程 MCP | `backend/services/mcp/`（端口 `8010`） | `electron/src/features/user-center/components/McpSettings.tsx` |
| QuantBot / QwenPaw | `docker/Dockerfile.qwenpaw`、`scripts/quantbot_init.sh`（端口 `8088`） | QuantBot 对话入口 |
| 报告归档 | `backend/services/engine/routers/report_archive.py`（`/api/v1/reports`） | 技能中心「股票报告」页 |

---

## 9. 免责声明

> 本系统产出的所有分析报告与交易信号均由 AI 算法自动生成，可能存在误差或失效风险；实际投资决策请结合自身风险承受能力或咨询合规专业机构。**股市有风险，入市需谨慎。**
